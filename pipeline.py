#!/usr/bin/env python3
"""
Agent Workflow Kit — 多 agent 需求开发流水线。

设计原则：
- 文件是唯一事实源；agent 之间不靠聊天历史交接。
- 一个 orchestrator 驱动；Herdr pane 只负责可视化和交互。
- 测试在实现前冻结；实现者不能改测试来“通过”。
- 每个循环都有轮次上限；未决 blocking 升级人工。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    print("需要 Python 3.11+（tomllib）。", file=sys.stderr)
    raise

KIT_DIR = Path(__file__).resolve().parent
STAGES = ["spec", "plan", "review", "tests", "implement", "verify", "report"]

# verifier 复用 reviewer 的 CLI/模型配置，但用独立 agent 名和上下文。
ROLE_CONFIG = {
    "planner": "planner",
    "reviewer": "reviewer",
    "verifier": "reviewer",
    "implementer": "implementer",
    "reporter": "reporter",
}

EXCLUDE_DIRS = {
    ".git",
    ".agent-workflow",
    ".codex",
    ".claude",
    ".pi",
    "node_modules",
    "dist",
    "build",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "target",
    ".mypy_cache",
    ".pytest_cache",
    "coverage",
    "htmlcov",
}

DEFAULTS = {
    "project": {
        "root": "",
        "worktree": True,
        "branch_prefix": "agent/",
        "test_cmd": "",
        "lint_cmd": "",
        "lint_required": False,
        "test_paths": [],
        "agent_timeout": 1800,
        "shell_timeout": 1800,
    },
    "loop": {
        "plan_review_rounds": 2,
        "fix_rounds": 3,
        "human_gates": ["spec", "review"],
        "auto_approve": False,
    },
    "agents": {
        "planner": {"kind": "claude", "model": "", "args": []},
        "reviewer": {"kind": "codex", "model": "", "args": ["--sandbox", "workspace-write"]},
        "implementer": {"kind": "pi", "model": "", "args": []},
        "reporter": {"kind": "claude", "model": "", "args": []},
    },
    "herdr": {
        "mode": "auto",
        "pane_directions": ["right", "down", "down"],
        "report_in_pane": False,
    },
}


class PipelineError(Exception):
    def __init__(self, message: str, code: int = 5):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def eprint(*args, **kwargs) -> None:
    print(*args, file=sys.stderr, **kwargs)


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def parse_json_maybe(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except Exception:
                return None
    return None


def iter_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from iter_dicts(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from iter_dicts(value)


def deep_find_key(obj, key: str):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = deep_find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = deep_find_key(value, key)
            if found is not None:
                return found
    return None


def extract_pane_id(text: str) -> str | None:
    data = parse_json_maybe(text)
    if data is not None:
        value = deep_find_key(data, "pane_id")
        if isinstance(value, str):
            return value
        pane = deep_find_key(data, "pane")
        if isinstance(pane, dict):
            value = pane.get("pane_id") or pane.get("id")
            if isinstance(value, str):
                return value
    match = re.search(r'"pane_id"\s*:\s*"([^"]+)"', text or "")
    return match.group(1) if match else None


def tail_text(path: Path, lines: int = 40) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    return "\n".join(content[-lines:])


def tail_file(path: Path, lines: int = 40) -> str:
    text = tail_text(path, lines)
    return f"\n--- {path} 末尾 ---\n{text}\n" if text else ""


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------


def sh(
    cmd: list[str],
    cwd: Path | None = None,
    timeout: float | None = None,
    env: dict | None = None,
):
    """返回 (returncode, stdout, stderr, timed_out)。"""
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env=env,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc), False
    except Exception as exc:  # pragma: no cover
        return 126, "", str(exc), False

    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = "", ""
        return 124, out or "", err or "", True


def run_shell(cmd: str, cwd: Path, timeout: float, log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write(f"$ {cmd}\n\n")
        handle.flush()
        try:
            proc = subprocess.Popen(
                cmd,
                shell=True,
                executable="/bin/bash",
                cwd=str(cwd),
                stdout=handle,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        except Exception as exc:
            handle.write(f"\n[启动失败] {exc}\n")
            return 127

        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            handle.write("\n[TIMEOUT]\n")
            handle.flush()
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
            return 124


# ---------------------------------------------------------------------------
# 配置与状态
# ---------------------------------------------------------------------------


def load_config(path: Path) -> dict:
    with open(path, "rb") as handle:
        raw = tomllib.load(handle)
    return deep_merge(DEFAULTS, raw)


def load_state(task_dir: Path) -> dict:
    state_file = task_dir / "state.json"
    if not state_file.exists():
        raise PipelineError(f"找不到 {state_file}", 2)
    return json.loads(state_file.read_text(encoding="utf-8"))


def save_state(task_dir: Path, state: dict) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    tmp = task_dir / "state.json.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, task_dir / "state.json")


def find_task_dir(task: str | None, explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if (path / "state.json").exists():
            return path
        raise PipelineError(f"目录里没有 state.json：{path}", 2)

    if task:
        start = Path.cwd().resolve()
        for base in [start, *start.parents]:
            candidate = base / ".agent-workflow" / "tasks" / task
            if (candidate / "state.json").exists():
                return candidate

        registry = registry_dir() / f"{task}.json"
        if registry.exists():
            try:
                data = json.loads(registry.read_text(encoding="utf-8"))
                candidate = Path(data["task_dir"]).expanduser().resolve()
                if (candidate / "state.json").exists():
                    return candidate
            except Exception:
                pass

        candidate = KIT_DIR / "tasks" / task
        if (candidate / "state.json").exists():
            return candidate

    raise PipelineError("找不到任务。用 --task 或 --task-dir 指定。", 2)


def registry_dir() -> Path:
    return Path(os.environ.get("AW_REGISTRY_DIR", str(KIT_DIR / "tasks")))


def write_registry(slug: str, task_dir: Path, state: dict) -> None:
    try:
        regdir = registry_dir()
        regdir.mkdir(parents=True, exist_ok=True)
        registry = regdir / f"{slug}.json"
        if registry.exists():
            try:
                old = json.loads(registry.read_text(encoding="utf-8"))
                if old.get("task_dir") != str(task_dir):
                    eprint(
                        f"[warn] 覆盖任务 slug `{slug}` 的注册记录："
                        f"{old.get('task_dir')} -> {task_dir}"
                    )
            except Exception:
                pass
        registry.write_text(
            json.dumps(
                {
                    "task": slug,
                    "task_dir": str(task_dir),
                    "worktree": state.get("worktree", ""),
                    "root": state.get("root", ""),
                    "created_at": state.get("created_at", now_iso()),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as exc:  # 注册表失败不影响主流程
        eprint(f"[warn] 写入任务注册表失败：{exc}")


# ---------------------------------------------------------------------------
# git 工具
# ---------------------------------------------------------------------------


def git_out(path: Path, args: list[str]):
    return sh(["git", "-C", str(path), *args])


def is_git_repo(path: Path) -> bool:
    rc, out, _, _ = git_out(path, ["rev-parse", "--is-inside-work-tree"])
    return rc == 0 and out.strip() == "true"


def current_branch(path: Path) -> str:
    rc, out, _, _ = git_out(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    return out.strip() if rc == 0 else ""


def ensure_exclude(worktree: Path) -> None:
    rc, out, _, _ = git_out(worktree, ["rev-parse", "--git-path", "info/exclude"])
    if rc != 0:
        return
    exclude = Path(out.strip())
    if not exclude.is_absolute():
        exclude = (worktree / exclude).resolve()
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if ".agent-workflow/" not in lines:
        lines.append(".agent-workflow/")
        exclude.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 标记解析
# ---------------------------------------------------------------------------


def marker_int(path: Path, key: str, fallback: int | None = None) -> int:
    text = read_text(path)
    values = re.findall(rf"(?m)^\s*{re.escape(key)}\s*:\s*(\d+)\s*$", text)
    if values:
        return int(values[-1])
    if fallback is not None:
        return fallback
    raise PipelineError(f"{path.name} 缺少标记 `{key}: <n>`", 5)


def marker_word(path: Path, key: str) -> str | None:
    text = read_text(path)
    values = re.findall(rf"(?m)^\s*{re.escape(key)}\s*:\s*([A-Z_]+)\s*$", text)
    return values[-1] if values else None


def count_blocking(text: str) -> int:
    table = re.findall(r"(?im)^\|\s*[^|\n]+\|\s*blocking\s*\|", text)
    lines = re.findall(r"(?im)^\s*severity\s*:\s*blocking\s*$", text)
    return len(table) + len(lines)


def has_marker_line(path: Path, marker: str) -> bool:
    return any(line.strip() == marker for line in read_text(path).splitlines())


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


class Pipeline:
    def __init__(self, cfg: dict, state: dict, task_dir: Path, args):
        self.cfg = cfg
        self.state = state
        self.task_dir = Path(task_dir).resolve()
        self.args = args
        self.worktree = Path(state["worktree"]).resolve()
        self.dry = bool(getattr(args, "dry_run", False))
        self.yes = bool(getattr(args, "yes", False))
        self.mode = self._choose_mode()
        self.herdr_agents = self.state.setdefault("herdr", {}).setdefault("agents", {})

    # -- 基础 ---------------------------------------------------------------

    def p(self, name: str) -> Path:
        return self.task_dir / name

    def project(self) -> dict:
        return self.cfg["project"]

    def loop(self) -> dict:
        return self.cfg["loop"]

    def agent_cfg(self, role: str) -> dict:
        key = ROLE_CONFIG.get(role, role)
        agent = dict(self.cfg["agents"].get(key, {}))
        agent.setdefault("kind", "claude")
        agent.setdefault("model", "")
        agent.setdefault("args", [])
        return agent

    def agent_name(self, role: str) -> str:
        slug = re.sub(r"[^a-z0-9_-]", "", str(self.state.get("task", "task")).lower())[:12]
        return f"aw-{slug or 'task'}-{role}"[:32]

    def _choose_mode(self) -> str:
        mode = str(self.cfg["herdr"].get("mode", "auto"))
        if mode == "off":
            return "headless"
        if os.environ.get("HERDR_ENV") == "1":
            return "herdr"
        if mode == "on":
            raise PipelineError(
                "config herdr.mode = \"on\"，但当前不在 Herdr pane 内（HERDR_ENV != 1）。",
                2,
            )
        return "headless"

    def mark(self, stage: str, status: str, **extra) -> None:
        entry = self.state.setdefault("stages", {}).setdefault(stage, {})
        entry.update({"status": status, "updated": now_iso(), **extra})
        save_state(self.task_dir, self.state)

    def render(self, name: str, **extra) -> str:
        contract = read_text(KIT_DIR / "prompts" / "_contract.md")
        body = read_text(KIT_DIR / "prompts" / name)
        ctx = {
            "WORKTREE": str(self.worktree),
            "TASK_DIR": str(self.task_dir),
            "TASK": self.state.get("task", ""),
            "BRANCH": self.state.get("branch", ""),
            "REQUEST_FILE": str(self.p("request.md")),
            "SPEC_FILE": str(self.p("spec.md")),
            "PLAN_FILE": str(self.p("plan.md")),
            "TEST_CMD": self.project().get("test_cmd", ""),
            "LINT_CMD": self.project().get("lint_cmd", ""),
            "TEST_PATHS": ", ".join(self.project().get("test_paths", [])),
            "EVIDENCE_FILE": str(self.p("evidence.md")),
            "ROUND": "",
            "TEST_LOG": "",
        }
        ctx.update({key: str(value) for key, value in extra.items()})
        text = f"{contract}\n\n---\n\n{body}"
        for key, value in ctx.items():
            text = text.replace("{{" + key + "}}", value)
        left = sorted(set(re.findall(r"\{\{([A-Z0-9_]+)\}\}", text)))
        if left:
            eprint(f"[warn] prompt {name} 有未替换占位符：{left}")
        return text

    def require(self, name: str, min_bytes: int = 20) -> Path:
        path = self.p(name) if "/" not in name else Path(name)
        if not path.exists():
            latest = self._latest_log_tail()
            raise PipelineError(f"缺少产物：{path}{latest}", 5)
        if path.stat().st_size < min_bytes:
            raise PipelineError(f"产物过小（{path.stat().st_size} bytes）：{path}", 5)
        return path

    def warn_marker(self, name: str, marker: str) -> None:
        text = read_text(self.p(name))
        if marker not in text:
            eprint(f"[warn] {name} 缺少标记 {marker}")

    def _latest_log_tail(self) -> str:
        logs = sorted(
            (self.task_dir / "logs").glob("*.log"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        return tail_file(logs[0]) if logs else ""

    # -- agent 调用 ---------------------------------------------------------

    def run_agent(self, role: str, prompt_name: str, stage: str, **extra) -> str:
        prompt = self.render(prompt_name, **extra)
        if self.mode == "herdr" and not (
            role == "reporter" and not self.cfg["herdr"].get("report_in_pane", False)
        ):
            return self._herdr_run(role, prompt, stage)
        return self._headless_run(role, prompt, stage)

    def _headless_cmd(self, agent: dict, prompt: str) -> list[str]:
        kind = agent["kind"]
        model = agent.get("model", "")
        extra = list(agent.get("args", []))
        if kind == "claude":
            cmd = ["claude", "-p"]
            if model:
                cmd += ["--model", model]
            cmd += ["--permission-mode", "acceptEdits", "--output-format", "text"]
        elif kind == "codex":
            cmd = ["codex", "exec"]
            if model:
                cmd += ["--model", model]
            cmd += ["--skip-git-repo-check"]
        elif kind == "pi":
            cmd = ["pi", "-p"]
            if model:
                cmd += ["--model", model]
        else:
            raise PipelineError(f"不支持的 agent kind：{kind}", 2)
        return cmd + extra + [prompt]

    def _headless_env(self) -> dict:
        """避免 headless 子进程继承 Herdr pane 身份，干扰 Herdr 的 agent 状态。"""
        return {key: value for key, value in os.environ.items() if not key.startswith("HERDR_")}

    def _headless_run(self, role: str, prompt: str, stage: str) -> str:
        agent = self.agent_cfg(role)
        cmd = self._headless_cmd(agent, prompt)
        timeout = int(self.project().get("agent_timeout", 1800))
        log = self.task_dir / "logs" / f"{stage}-{role}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"    → {role} ({agent['kind']}: {agent.get('model') or 'default'}) "
            f"timeout={timeout}s"
        )
        code, out, err, timed = sh(
            cmd, cwd=self.worktree, timeout=timeout, env=self._headless_env()
        )
        log.write_text(
            f"$ {' '.join(cmd[:6])} ...\n\n[stdout]\n{out}\n[stderr]\n{err}\n",
            encoding="utf-8",
        )
        if timed:
            raise PipelineError(f"{role} 超时（{timeout}s）。日志：{log}", 4)
        if code != 0:
            raise PipelineError(
                f"{role} 退出码 {code}。日志：{log}{tail_file(log)}", 5
            )
        return out

    # -- Herdr --------------------------------------------------------------

    def _herdr_error(self, text: str):
        data = parse_json_maybe(text)
        if isinstance(data, dict):
            return data.get("error")
        if '"error"' in (text or "") and '"code"' in (text or ""):
            return {"code": "unknown", "message": text}
        return None

    def _agent_list_data(self):
        rc, out, err, _ = sh(["herdr", "agent", "list"], cwd=self.worktree, timeout=30)
        if rc != 0:
            return None
        return parse_json_maybe(out)

    def _agent_exists(self, name: str) -> bool:
        data = self._agent_list_data()
        if data is None:
            return False
        for obj in iter_dicts(data):
            if obj.get("name") == name:
                return True
        return False

    def _agent_state(self, name: str) -> str:
        data = self._agent_list_data()
        if data is None:
            return ""
        for obj in iter_dicts(data):
            if obj.get("name") == name:
                return str(
                    obj.get("agent_status")
                    or obj.get("state")
                    or obj.get("status")
                    or ""
                )
        return ""

    def _notify(self, title: str, body: str, sound: str = "request") -> None:
        print(f"[notify] {title}: {body}")
        if self.mode == "herdr":
            sh(
                ["herdr", "notification", "show", title, "--body", body, "--sound", sound],
                cwd=self.worktree,
                timeout=15,
            )

    def _new_pane(self) -> str:
        directions = self.cfg["herdr"].get("pane_directions") or ["right", "down", "down"]
        direction = directions[len(self.herdr_agents) % len(directions)]
        cmd = [
            "herdr",
            "pane",
            "split",
            "--current",
            "--direction",
            direction,
            "--cwd",
            str(self.worktree),
            "--no-focus",
        ]
        rc, out, err, timed = sh(cmd, cwd=self.worktree, timeout=30)
        if timed or rc != 0:
            raise PipelineError(f"Herdr pane split 失败：{err or out}", 5)
        error = self._herdr_error(out + err)
        if error:
            raise PipelineError(f"Herdr pane split 失败：{error}", 5)
        pane = extract_pane_id(out)
        if not pane:
            raise PipelineError(f"无法从 Herdr 输出解析 pane_id：{out}", 5)
        return pane

    def _herdr_start_args(self, agent: dict) -> list[str]:
        kind = agent["kind"]
        model = agent.get("model", "")
        extra = list(agent.get("args", []))
        if kind == "claude":
            args = ["--permission-mode", "acceptEdits"]
            if model:
                args = ["--model", model] + args
            return args + extra
        if kind == "codex":
            args = []
            if model:
                args += ["-m", model]
            return args + extra
        if kind == "pi":
            args = []
            if model:
                args += ["--model", model]
            return args + extra
        raise PipelineError(f"不支持的 agent kind：{kind}", 2)

    def _start_agent(self, name: str, agent: dict, pane: str) -> bool:
        args = self._herdr_start_args(agent)
        cmd = ["herdr", "agent", "start", name, "--kind", agent["kind"], "--pane", pane]
        if args:
            cmd += ["--"] + args
        for attempt in range(2):
            rc, out, err, timed = sh(cmd, cwd=self.worktree, timeout=180)
            if not timed and rc == 0 and not self._herdr_error(out + err):
                return True
            if self._agent_exists(name):
                return True
            if attempt == 0:
                time.sleep(1.5)
        return False

    def _ensure_agent(self, role: str) -> str:
        name = self.agent_name(role)
        if self._agent_exists(name):
            return name

        agent = self.agent_cfg(role)
        entry = self.herdr_agents.get(name, {})
        pane = entry.get("pane")
        started = False
        if pane:
            started = self._start_agent(name, agent, pane)
        if not started:
            pane = self._new_pane()
            started = self._start_agent(name, agent, pane)
        if not started:
            raise PipelineError(
                f"无法启动 Herdr agent {name}（kind={agent['kind']}）。"
                "检查 pane 是否在 shell 提示符、CLI 是否已登录。",
                5,
            )
        self.herdr_agents[name] = {
            "pane": pane,
            "kind": agent["kind"],
            "model": agent.get("model", ""),
        }
        save_state(self.task_dir, self.state)
        return name

    def _wait_ready(self, name: str) -> None:
        state = self._agent_state(name)
        if state == "blocked":
            self._notify(
                "Agent 需要人工处理",
                f"{name} 处于 blocked 状态，去对应 pane 回答后重新 run。",
            )
            raise PipelineError(f"Herdr agent {name} 处于 blocked 状态", 3)
        if state == "working":
            timeout_ms = str(int(self.project().get("agent_timeout", 1800)) * 1000)
            print(f"    … {name} 仍在工作，等待 idle/done")
            rc, out, err, timed = sh(
                [
                    "herdr",
                    "agent",
                    "wait",
                    name,
                    "--until",
                    "idle",
                    "--until",
                    "done",
                    "--timeout",
                    timeout_ms,
                ],
                cwd=self.worktree,
                timeout=int(self.project().get("agent_timeout", 1800)) + 60,
            )
            if timed or rc != 0:
                raise PipelineError(f"Herdr agent {name} 等待就绪超时", 4)

    def _herdr_run(self, role: str, prompt: str, stage: str) -> str:
        name = self._ensure_agent(role)
        self._wait_ready(name)
        timeout = int(self.project().get("agent_timeout", 1800))
        timeout_ms = str(timeout * 1000)
        log = self.task_dir / "logs" / f"{stage}-{role}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        print(f"    → {role} (herdr:{name}) timeout={timeout}s")

        rc, out, err, timed = sh(
            [
                "herdr",
                "agent",
                "prompt",
                name,
                prompt,
                "--wait",
                "--timeout",
                timeout_ms,
            ],
            cwd=self.worktree,
            timeout=timeout + 120,
        )
        combined = f"{out}\n{err}"
        log.write_text(f"[prompt]\n{combined}\n", encoding="utf-8")

        if timed:
            self._notify(
                "Agent 超时",
                f"{name} 超过 {timeout}s 未结束；检查 pane 或 logs。",
            )
            raise PipelineError(f"{role} 超时。日志：{log}", 4)

        error = self._herdr_error(combined)
        if "agent_blocked" in combined or (error and "blocked" in str(error)):
            self._notify(
                "Agent 需要人工处理",
                f"{name} 被审批/问题阻塞；处理后重新 run。",
            )
            raise PipelineError(f"{role} 被阻塞（agent_blocked）。日志：{log}", 3)
        if rc != 0 or error:
            raise PipelineError(
                f"{role} 提交失败 rc={rc} error={error}。日志：{log}", 5
            )

        state = self._agent_state(name)
        if state == "blocked":
            self._notify(
                "Agent 需要人工处理",
                f"{name} 提交后处于 blocked 状态；处理后重新 run。",
            )
            raise PipelineError(f"{role} 提交后处于 blocked 状态。日志：{log}", 3)

        rc2, read_out, read_err, _ = sh(
            ["herdr", "agent", "read", name, "--lines", "600"],
            cwd=self.worktree,
            timeout=60,
        )
        log.write_text(
            f"[prompt]\n{combined}\n\n[read]\n{read_out}\n{read_err}\n",
            encoding="utf-8",
        )
        return read_out

    # -- 冻结 ---------------------------------------------------------------

    def repo_snapshot(self) -> set[str] | None:
        """当前 worktree 的未提交改动路径；非 git 返回 None。"""
        if not is_git_repo(self.worktree):
            return None
        rc, out, _, _ = git_out(self.worktree, ["status", "--porcelain"])
        if rc != 0:
            return None
        paths: set[str] = set()
        for line in out.splitlines():
            if len(line) < 4:
                continue
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ")[-1]
            path = path.strip().strip('"')
            parts = Path(path).parts
            if any(part in EXCLUDE_DIRS for part in parts):
                continue
            paths.add(path)
        return paths

    def check_no_changes(self, stage: str, before: set[str] | None) -> None:
        if before is None:
            return
        after = self.repo_snapshot()
        if after is None:
            return
        added = sorted(after - before)
        removed = sorted(before - after)
        if added or removed:
            self.mark(stage, "failed", reason="unexpected repo changes")
            details = []
            if added:
                details.append(f"新增/修改：{', '.join(added)}")
            if removed:
                details.append(f"删除：{', '.join(removed)}")
            raise PipelineError(
                f"{stage} 阶段不应修改仓库，但发现改动：\n" + "\n".join(details),
                7,
            )

    def compute_freeze(self) -> dict:
        patterns = self.project().get("test_paths", []) or []
        files: dict[str, str] = {}
        for pattern in patterns:
            for path in self.worktree.glob(pattern):
                if not path.is_file():
                    continue
                rel = path.relative_to(self.worktree)
                if any(part in EXCLUDE_DIRS for part in rel.parts):
                    continue
                files[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
        return {"files": files, "created": now_iso()}

    def check_freeze(self, stage: str) -> None:
        frozen = self.state.get("test_freeze")
        if not frozen:
            return
        current = self.compute_freeze()["files"]
        old = frozen.get("files", {})
        if current == old:
            return
        added = sorted(set(current) - set(old))
        removed = sorted(set(old) - set(current))
        changed = sorted(key for key in set(current) & set(old) if current[key] != old[key])
        details = []
        if added:
            details.append(f"新增：{', '.join(added)}")
        if removed:
            details.append(f"删除：{', '.join(removed)}")
        if changed:
            details.append(f"修改：{', '.join(changed)}")
        self.mark(stage, "failed", reason="test files changed")
        raise PipelineError(
            "测试文件被修改，拒绝继续（测试已冻结）。\n" + "\n".join(details) +
            "\n如果确实需要改测试，回到 tests/spec 阶段并由人确认。",
            6,
        )

    # -- gate ---------------------------------------------------------------

    def gate_after(self, stage: str) -> None:
        gates = self.loop().get("human_gates", []) or []
        if stage not in gates:
            return

        status = str(self.state["stages"].get(stage, {}).get("status", ""))
        if self.dry:
            if status == "needs_human":
                self.mark(stage, "done", approved="dry-run")
            return

        if self.loop().get("auto_approve", False):
            if status == "needs_human":
                if stage == "review" and self.state.get("review_open_blocking", 0):
                    eprint(
                        f"[warn] auto_approve 豁免了 review 阶段，仍有 "
                        f"{self.state.get('review_open_blocking')} 个未决 blocking。"
                    )
                self.mark(stage, "done", approved="auto")
            return

        if self.yes:
            # --yes 只跳过交互提示，不豁免未决问题。
            if status == "needs_human":
                raise PipelineError(
                    f"阶段 {stage} 仍有未决问题；--yes 不会自动豁免。"
                    "请处理，或显式设置 auto_approve = true。",
                    3,
                )
            return

        if not sys.stdin.isatty():
            raise PipelineError(
                f"阶段 {stage} 需要人工确认，但当前不是交互终端。加 --yes 跳过。",
                2,
            )

        print(f"\n=== 人工确认：{stage} ===")
        if stage == "spec":
            print(tail_text(self.p("spec.md"), 80))
        elif stage == "review":
            blocking = self.state.get("review_open_blocking", 0)
            print(f"open blocking: {blocking}")
            for path in sorted(self.task_dir.glob("review-*.md")):
                print(f"\n--- {path.name} ---")
                print(tail_text(path, 60))
            if blocking:
                print("\n[!] 仍有未决 blocking。批准意味着你接受这些风险。")

        answer = input("\n批准并继续？[y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            self.mark(stage, "blocked", reason="human rejected")
            raise PipelineError(f"人工拒绝继续（{stage}）", 3)
        if status == "needs_human":
            self.mark(stage, "done", approved="human")

    # -- 阶段 ---------------------------------------------------------------

    def run_stage(self, stage: str) -> None:
        method = getattr(self, f"stage_{stage}", None)
        if method is None:
            raise PipelineError(f"未知阶段：{stage}", 2)
        print(f"\n==> [{stage}]")
        method()

    def stage_spec(self) -> None:
        self.mark("spec", "running")
        if self.dry:
            self._dry_spec()
        else:
            self.run_agent("planner", "01-spec.md", "spec")
        self.require("spec.md", 40)
        self.warn_marker("spec.md", "SPEC_DONE")
        self.mark("spec", "done")

    def stage_plan(self) -> None:
        self.mark("plan", "running")
        if self.dry:
            self._dry_plan()
        else:
            self.run_agent("planner", "02-plan.md", "plan")
        self.require("plan.md", 40)
        self.warn_marker("plan.md", "PLAN_DONE")
        self.mark("plan", "done")

    def stage_review(self) -> None:
        self.mark("review", "running")
        max_rounds = int(self.loop().get("plan_review_rounds", 2))
        open_blocking = 0
        last_blocking = 0
        confirmed = False

        for round_no in range(1, max_rounds + 1):
            self.state.setdefault("rounds", {})["review"] = round_no
            save_state(self.task_dir, self.state)

            if self.dry:
                self._dry_review(round_no)
            else:
                before = self.repo_snapshot()
                self.run_agent(
                    "reviewer", "03-review-plan.md", "review", ROUND=round_no
                )
                self.check_no_changes("review", before)

            review = self.p(f"review-plan-round{round_no}.md")
            self.require(str(review), 40)
            blocking = marker_int(
                review, "BLOCKING", fallback=count_blocking(read_text(review))
            )
            last_blocking = blocking
            print(f"    round {round_no}: blocking={blocking}")

            if blocking == 0:
                confirmed = True
                open_blocking = 0
                break

            if self.dry:
                self._dry_response(round_no)
            else:
                before = self.repo_snapshot()
                self.run_agent(
                    "planner", "04-revise-plan.md", "review-revise", ROUND=round_no
                )
                self.check_no_changes("review", before)

            response = self.p(f"review-response-round{round_no}.md")
            self.require(str(response), 30)
            open_blocking = marker_int(
                response, "OPEN_BLOCKING", fallback=blocking
            )
            print(f"    round {round_no}: open_blocking={open_blocking}")
            # 不在这里 break：修订后必须让 reviewer 再确认一轮。

        if not confirmed:
            open_blocking = max(open_blocking, last_blocking)
        self.state["review_open_blocking"] = open_blocking
        if confirmed:
            self.mark("review", "done", open_blocking=0)
        else:
            self.mark("review", "needs_human", open_blocking=open_blocking)

    def stage_tests(self) -> None:
        self.mark("tests", "running")
        if self.dry:
            self._dry_tests()
        else:
            self.run_agent("planner", "05-tests.md", "tests")
        self.require("tests.md", 20)

        initial_rc = None
        test_cmd = self.project().get("test_cmd", "")
        if not self.dry and test_cmd:
            initial_rc = run_shell(
                test_cmd,
                self.worktree,
                int(self.project().get("shell_timeout", 1800)),
                self.p("tests-initial.log"),
            )
            self.state["tests_initial_rc"] = initial_rc
            if initial_rc == 0:
                eprint(
                    "[warn] 实现前测试已经通过；确认这些测试真的覆盖了新行为，"
                    "否则回到 spec/tests 阶段。"
                )

        freeze = self.compute_freeze()
        self.state["test_freeze"] = freeze
        count = len(freeze["files"])
        if count == 0:
            eprint(
                "[warn] 没有匹配到测试文件（test_paths 为空或未命中）；"
                "本次不会做测试冻结校验。"
            )
        self.mark("tests", "done", frozen=count, initial_rc=initial_rc)

    def stage_implement(self) -> None:
        self.mark("implement", "running")
        self.check_freeze("implement")

        if self.dry:
            self._dry_implement()
        else:
            self.run_agent("implementer", "06-implement.md", "implement")

        notes = self.require("implement-notes.md", 20)
        if has_marker_line(notes, "ESCALATE"):
            self.mark("implement", "needs_human", reason="implementer escalate")
            raise PipelineError(f"实现阶段需要人工：{notes}", 3)

        self.check_freeze("implement")

        test_cmd = self.project().get("test_cmd", "")
        if not self.dry and test_cmd:
            rc = run_shell(
                test_cmd,
                self.worktree,
                int(self.project().get("shell_timeout", 1800)),
                self.p("implement-test.log"),
            )
            self.state["implement_test_rc"] = rc

        self.mark("implement", "done")

    def stage_verify(self) -> None:
        self.mark("verify", "running")
        test_cmd = self.project().get("test_cmd", "")
        if not test_cmd:
            raise PipelineError("config project.test_cmd 为空，无法验证。", 2)

        max_fix = int(self.loop().get("fix_rounds", 3))
        shell_timeout = int(self.project().get("shell_timeout", 1800))
        lint_cmd = self.project().get("lint_cmd", "")
        lint_required = bool(self.project().get("lint_required", False))

        for round_no in range(0, max_fix + 1):
            if self.dry:
                self._dry_verify(round_no)
                self.mark("verify", "done", rounds=0)
                return

            test_log = self.p(f"verify-round{round_no}.log")
            test_rc = run_shell(test_cmd, self.worktree, shell_timeout, test_log)

            lint_rc = 0
            if lint_cmd:
                lint_rc = run_shell(
                    lint_cmd,
                    self.worktree,
                    shell_timeout,
                    self.p(f"verify-lint-round{round_no}.log"),
                )

            ok = test_rc == 0 and (lint_rc == 0 or not lint_required)
            self.state.setdefault("verify", {})[f"round{round_no}"] = {
                "test_rc": test_rc,
                "lint_rc": lint_rc,
            }
            save_state(self.task_dir, self.state)
            print(f"    round {round_no}: test_rc={test_rc} lint_rc={lint_rc}")

            if ok:
                self._write_final_test_report(round_no, test_rc, lint_rc)
                self.mark("verify", "done", rounds=round_no)
                return

            if round_no >= max_fix:
                break

            triage_round = round_no + 1
            before = self.repo_snapshot()
            self.run_agent(
                "verifier",
                "07-verify.md",
                "verify-triage",
                ROUND=triage_round,
                TEST_LOG=str(test_log),
            )
            self.check_no_changes("verify", before)
            report = self.p(f"test-report-round{triage_round}.md")
            self.require(str(report), 20)
            result = marker_word(report, "RESULT") or "FAIL"
            print(f"    verifier: {result}")

            if result == "NEEDS_HUMAN":
                self.mark("verify", "needs_human", reason="verifier needs human")
                raise PipelineError(f"验证需要人工：{report}", 3)
            if result == "PASS":
                self.mark(
                    "verify",
                    "needs_human",
                    reason="verifier PASS but local test failed",
                )
                raise PipelineError(
                    "验证结果与本地测试不一致：verifier 判 PASS，但测试命令失败。"
                    "可能是环境差异，需要人工。",
                    3,
                )

            self.check_freeze("verify")
            self.run_agent(
                "implementer",
                "08-fix.md",
                "fix",
                ROUND=triage_round,
            )
            notes = self.require(f"fix-notes-round{triage_round}.md", 20)
            if has_marker_line(notes, "ESCALATE"):
                self.mark("verify", "needs_human", reason="implementer escalate")
                raise PipelineError(f"修复阶段需要人工：{notes}", 3)
            self.check_freeze("verify")

        self.mark("verify", "failed", reason="tests did not pass")
        raise PipelineError(
            f"测试在 {max_fix} 轮修复后仍未通过。检查 verify-round*.log。", 5
        )

    def stage_report(self) -> None:
        self.mark("report", "running")
        self.write_evidence()
        if self.dry:
            self._dry_report()
        else:
            self.run_agent("reporter", "09-report.md", "report")
        self.require("report.md", 20)
        self.warn_marker("report.md", "REPORT_DONE")
        self.mark("report", "done")

    # -- 证据 ---------------------------------------------------------------

    def write_evidence(self) -> None:
        parts = [f"# 证据\n\n生成时间：{now_iso()}\n"]
        if is_git_repo(self.worktree):
            commands = [
                ("git status", ["status", "--porcelain"]),
                ("git diff --stat", ["diff", "--stat"]),
                ("git diff --name-status", ["diff", "--name-status"]),
                ("git log", ["log", "--oneline", "-10"]),
            ]
            for label, args in commands:
                rc, out, err, _ = git_out(self.worktree, args)
                parts.append(f"## {label}\n```\n{out}{err}\n```\n")
        else:
            parts.append("## git\n非 git 仓库，跳过 git 证据。\n")

        logs = sorted(
            (self.task_dir / "logs").glob("*.log"),
            key=lambda item: item.stat().st_mtime,
        )
        for log in logs:
            parts.append(f"## {log.name}\n```\n{tail_text(log, 80)}\n```\n")

        self.p("evidence.md").write_text("\n".join(parts), encoding="utf-8")

    def _write_final_test_report(self, round_no: int, test_rc: int, lint_rc: int) -> None:
        test_cmd = self.project().get("test_cmd", "")
        lint_cmd = self.project().get("lint_cmd", "")
        text = f"""# 测试报告（最终）

- 测试命令：`{test_cmd}`
- 测试退出码：{test_rc}
- lint 命令：`{lint_cmd or "（未配置）"}`
- lint 退出码：{lint_rc}

## 日志尾部

```
{tail_text(self.p(f"verify-round{round_no}.log"), 80)}
```

RESULT: PASS
"""
        self.p("test-report-final.md").write_text(text, encoding="utf-8")

    # -- 运行 ---------------------------------------------------------------

    def run_all(self, from_stage: str | None = None) -> None:
        if from_stage:
            if from_stage not in STAGES:
                raise PipelineError(f"未知阶段：{from_stage}", 2)
            index = STAGES.index(from_stage)
            for stage in STAGES[index:]:
                self.state["stages"][stage] = {"status": "pending"}
            save_state(self.task_dir, self.state)

        for stage in STAGES:
            status = str(self.state["stages"].get(stage, {}).get("status", "pending"))

            if status == "done":
                print(f"==> [{stage}] 已完成，跳过")
                continue

            if status == "needs_human":
                self.gate_after(stage)
                status = str(self.state["stages"].get(stage, {}).get("status", ""))
                if status == "done":
                    print(f"==> [{stage}] 人工批准后继续")
                    continue
                raise PipelineError(
                    f"阶段 {stage} 需要人工处理；处理后重新 run。"
                    f"（状态：{status}）",
                    3,
                )

            self.run_stage(stage)
            self.gate_after(stage)
            status = str(self.state["stages"].get(stage, {}).get("status", ""))
            if status == "needs_human":
                raise PipelineError(
                    f"阶段 {stage} 需要人工处理；处理后重新 run。",
                    3,
                )

        print("\n全部阶段完成。")
        print(f"  report:   {self.p('report.md')}")
        print(f"  worktree: {self.worktree}")
        print(f"  branch:   {self.state.get('branch', '')}")
        print("下一步：人工检查 git diff、测试日志和报告，再决定是否合并。")

    # -- dry-run 产物 -------------------------------------------------------

    def _write(self, name: str, text: str) -> None:
        self.p(name).write_text(text, encoding="utf-8")

    def _dry_spec(self) -> None:
        self._write(
            "spec.md",
            """# 规格说明（dry-run）

## 问题与背景

dry-run 模拟产物。

## 目标

- 验证流水线状态机。

## 非目标

- 不调用真实模型。

## 验收标准

### AC-1: 流水线可完成

- Given 一个 dry-run 任务
- When 运行 run
- Then 所有阶段完成，report.md 存在
- 验证方式：人工检查

## 风险

无。

SPEC_DONE
""",
        )

    def _dry_plan(self) -> None:
        self._write(
            "plan.md",
            """# 实现方案（dry-run）

## 方案概述

只写产物，不调模型。

## 文件级改动

| 文件 | 改动 | 原因 | 对应验收标准 |
|---|---|---|---|
| `.agent-workflow/tasks/*` | 生成产物 | 模拟 | AC-1 |

## 测试计划

| 验收标准 | 测试文件 | 测试类型 | 说明 |
|---|---|---|---|
| AC-1 | 无 | 人工 | dry-run |

PLAN_DONE
""",
        )

    def _dry_review(self, round_no: int) -> None:
        self._write(
            f"review-plan-round{round_no}.md",
            f"""# 方案评审（第 {round_no} 轮，dry-run）

## 结论

模拟评审通过。

## Findings

| id | severity | claim | evidence | proposed_change |
|---|---|---|---|---|
| R1 | non-blocking | dry-run 不评审真实内容 | `plan.md:1` | 无 |

BLOCKING: 0
""",
        )

    def _dry_response(self, round_no: int) -> None:
        self._write(
            f"review-response-round{round_no}.md",
            f"""# 评审回应（第 {round_no} 轮，dry-run）

| id | decision | reason | change_ref |
|---|---|---|---|
| R1 | accept | 模拟 | `plan.md` |

OPEN_BLOCKING: 0
""",
        )

    def _dry_tests(self) -> None:
        self._write(
            "tests.md",
            """# 验收测试（dry-run）

- 测试文件：无
- 覆盖：AC-1
- 状态：模拟

TESTS_READY: 0
""",
        )
        self._write("tests-initial.log", "[dry-run] 未执行测试命令。\n")

    def _dry_implement(self) -> None:
        self._write(
            "implement-notes.md",
            """# 实现记录（dry-run）

- 改动：无
- 测试：模拟
- 偏差：无

IMPLEMENT_DONE
""",
        )

    def _dry_verify(self, round_no: int) -> None:
        self._write(f"verify-round{round_no}.log", "[dry-run] 测试视为通过。\n")
        self._write(
            "test-report-final.md",
            """# 测试报告（最终，dry-run）

- 测试命令：未执行
- 结果：模拟通过

RESULT: PASS
""",
        )

    def _dry_report(self) -> None:
        self._write(
            "report.md",
            """# 任务报告（dry-run）

## 目标与结果

模拟完成。

## 测试与验证

dry-run，未调用模型、未执行测试。

## 风险

无。

REPORT_DONE
""",
        )


# ---------------------------------------------------------------------------
# CLI 命令
# ---------------------------------------------------------------------------


def cmd_init(args) -> int:
    config_path = Path(args.config).expanduser().resolve()
    cfg = load_config(config_path)

    slug = args.task
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", slug):
        raise PipelineError(
            "task 必须是 [a-z0-9][a-z0-9_-]{0,31}（小写字母/数字/下划线/连字符）。",
            2,
        )

    root = Path(args.root or cfg["project"].get("root") or Path.cwd()).expanduser().resolve()
    if not root.exists():
        raise PipelineError(f"root 不存在：{root}", 2)

    request = Path(args.request).expanduser().resolve()
    if not request.exists():
        raise PipelineError(f"request 文件不存在：{request}", 2)

    use_worktree = bool(cfg["project"].get("worktree", True)) and not args.no_worktree
    branch = ""
    worktree = root

    if use_worktree and not is_git_repo(root):
        eprint("[warn] 当前目录不是 git 仓库，退回在当前目录运行（不创建 worktree）。")
        use_worktree = False

    if use_worktree:
        worktree_base = root.parent / f"{root.name}-agent-worktrees"
        worktree = worktree_base / slug
        branch_prefix = cfg["project"].get("branch_prefix", "agent/")
        branch = f"{branch_prefix}{slug}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

        if worktree.exists() and not args.reuse:
            raise PipelineError(f"worktree 已存在：{worktree}（加 --reuse 复用）", 2)

        if not worktree.exists():
            rc, out, err, _ = sh(
                [
                    "git",
                    "-C",
                    str(root),
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    str(worktree),
                    "HEAD",
                ]
            )
            if rc != 0:
                eprint(f"[warn] 创建 worktree 失败，退回当前目录：{err or out}")
                worktree = root
                branch = current_branch(root)
                use_worktree = False
        else:
            branch = current_branch(worktree)

    if not branch:
        branch = current_branch(worktree)

    task_dir = worktree / ".agent-workflow" / "tasks" / slug
    if (task_dir / "state.json").exists() and not args.reuse:
        raise PipelineError(f"任务已存在：{task_dir}（加 --reuse 复用）", 2)

    (task_dir / "logs").mkdir(parents=True, exist_ok=True)
    dest_request = task_dir / "request.md"
    if request != dest_request:
        shutil.copyfile(request, dest_request)

    ensure_exclude(worktree)

    test_cmd = cfg["project"].get("test_cmd", "")
    if not test_cmd:
        eprint("[warn] config project.test_cmd 为空；verify 阶段无法自动判断通过。")

    state = {
        "version": 1,
        "task": slug,
        "root": str(root),
        "worktree": str(worktree),
        "branch": branch,
        "task_dir": str(task_dir),
        "config": str(config_path),
        "created_at": now_iso(),
        "stages": {stage: {"status": "pending"} for stage in STAGES},
        "rounds": {"review": 0},
        "test_freeze": None,
    }
    save_state(task_dir, state)
    if not getattr(args, "no_registry", False):
        write_registry(slug, task_dir, state)

    print("任务已创建")
    print(f"  worktree: {worktree}")
    print(f"  branch:   {branch}")
    print(f"  task dir: {task_dir}")
    print("\n下一步：")
    print(f"  python3 {Path(__file__).resolve()} run --task {slug}")
    return 0


def _pipeline_from_args(args, allow_from: bool = False) -> Pipeline:
    task_dir = find_task_dir(getattr(args, "task", None), getattr(args, "task_dir", None))
    state = load_state(task_dir)

    config_path = getattr(args, "config", None) or state.get("config")
    if not config_path:
        raise PipelineError("找不到 config 路径；用 --config 指定。", 2)
    cfg = load_config(Path(config_path).expanduser().resolve())

    return Pipeline(cfg, state, task_dir, args)


def cmd_run(args) -> int:
    pipeline = _pipeline_from_args(args)
    from_stage = getattr(args, "from_stage", None)
    pipeline.run_all(from_stage=from_stage)
    return 0


def cmd_stage(args) -> int:
    if args.stage not in STAGES:
        raise PipelineError(f"未知阶段：{args.stage}（可选：{', '.join(STAGES)}）", 2)
    pipeline = _pipeline_from_args(args)
    pipeline.run_stage(args.stage)
    pipeline.gate_after(args.stage)
    status = str(pipeline.state["stages"].get(args.stage, {}).get("status", ""))
    if status == "needs_human":
        raise PipelineError(f"阶段 {args.stage} 需要人工处理。", 3)
    print(f"\n阶段 {args.stage} 完成。")
    return 0


def cmd_status(args) -> int:
    task_dir = find_task_dir(args.task, args.task_dir)
    state = load_state(task_dir)

    print(f"task:     {state.get('task', '')}")
    print(f"worktree: {state.get('worktree', '')}")
    print(f"branch:   {state.get('branch', '')}")
    print(f"task dir: {task_dir}")
    freeze = state.get("test_freeze") or {}
    print(f"frozen test files: {len(freeze.get('files', {}))}")
    print(f"open blocking:     {state.get('review_open_blocking', 0)}")
    print()
    print(f"{'stage':10} {'status':12} artifact")
    print("-" * 48)
    artifacts = {
        "spec": "spec.md",
        "plan": "plan.md",
        "review": "review-plan-round*.md",
        "tests": "tests.md",
        "implement": "implement-notes.md",
        "verify": "test-report-final.md",
        "report": "report.md",
    }
    for stage in STAGES:
        status = str(state.get("stages", {}).get(stage, {}).get("status", "pending"))
        print(f"{stage:10} {status:12} {artifacts[stage]}")
    return 0


def cmd_selftest(args) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="agent-workflow-selftest-"))
    root = tmp / "demo"
    root.mkdir()

    try:
        for cmd in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "selftest@example.com"],
            ["git", "config", "user.name", "Selftest"],
        ):
            rc, out, err, _ = sh(cmd, cwd=root)
            if rc != 0:
                raise PipelineError(f"selftest git 初始化失败：{err or out}", 5)

        (root / "README.md").write_text("# demo\n", encoding="utf-8")
        rc, out, err, _ = sh(["git", "add", "."], cwd=root)
        if rc != 0:
            raise PipelineError(f"git add 失败：{err or out}", 5)
        rc, out, err, _ = sh(["git", "commit", "-q", "-m", "init"], cwd=root)
        if rc != 0:
            raise PipelineError(f"git commit 失败：{err or out}", 5)

        request = root / "request.md"
        request.write_text("# demo request\n\n验证流水线。\n", encoding="utf-8")

        config = tmp / "config.toml"
        config.write_text(
            """
[project]
worktree = true
branch_prefix = "agent/"
test_cmd = "true"
lint_cmd = ""
lint_required = false
test_paths = []
agent_timeout = 60
shell_timeout = 60

[loop]
plan_review_rounds = 1
fix_rounds = 1
human_gates = []
auto_approve = true

[agents.planner]
kind = "claude"
model = ""
args = []

[agents.reviewer]
kind = "codex"
model = ""
args = []

[agents.implementer]
kind = "pi"
model = ""
args = []

[agents.reporter]
kind = "claude"
model = ""
args = []

[herdr]
mode = "off"
report_in_pane = false
""",
            encoding="utf-8",
        )

        rc = main(
            [
                "init",
                "--task",
                "demo",
                "--request",
                str(request),
                "--root",
                str(root),
                "--config",
                str(config),
                "--no-registry",
            ]
        )
        if rc != 0:
            raise PipelineError("selftest init 失败", rc)

        worktree = root.parent / f"{root.name}-agent-worktrees" / "demo"
        task_dir = worktree / ".agent-workflow" / "tasks" / "demo"
        if not (task_dir / "state.json").exists():
            raise PipelineError(f"selftest 找不到任务目录：{task_dir}", 5)

        rc = main(
            [
                "run",
                "--task-dir",
                str(task_dir),
                "--config",
                str(config),
                "--yes",
                "--dry-run",
            ]
        )
        if rc != 0:
            raise PipelineError("selftest run 失败", rc)

        state = load_state(task_dir)
        not_done = [
            stage
            for stage in STAGES
            if state.get("stages", {}).get(stage, {}).get("status") != "done"
        ]
        if not_done:
            raise PipelineError(f"selftest 阶段未完成：{not_done}", 5)
        if not (task_dir / "report.md").exists():
            raise PipelineError("selftest 未生成 report.md", 5)

        print("\nselftest OK")
        print(f"  task dir: {task_dir}")
        if args.keep:
            print(f"  保留临时目录：{tmp}")
            return 0
        shutil.rmtree(tmp, ignore_errors=True)
        return 0

    except Exception:
        print(f"\nselftest 失败，临时目录保留：{tmp}", file=sys.stderr)
        raise


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pipeline.py",
        description="Agent Workflow Kit：多 agent 需求开发流水线",
    )
    parser.add_argument("--version", action="version", version="1.0")

    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="创建任务/worktree/任务目录")
    init.add_argument("--task", required=True)
    init.add_argument("--request", required=True)
    init.add_argument("--root", default="")
    init.add_argument("--config", default=str(KIT_DIR / "config.toml"))
    init.add_argument("--no-worktree", action="store_true")
    init.add_argument("--reuse", action="store_true")
    init.add_argument(
        "--no-registry",
        action="store_true",
        help="不写入任务注册表（selftest/临时任务用）",
    )
    init.set_defaults(func=cmd_init)

    run = sub.add_parser("run", help="按顺序运行全部阶段（可恢复）")
    run.add_argument("--task", default=None)
    run.add_argument("--task-dir", default=None)
    run.add_argument("--config", default=None)
    run.add_argument("--from", dest="from_stage", default=None)
    run.add_argument("--yes", action="store_true", help="跳过人工 gate")
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(func=cmd_run)

    stage = sub.add_parser("stage", help="只运行一个阶段")
    stage.add_argument("stage", choices=STAGES)
    stage.add_argument("--task", default=None)
    stage.add_argument("--task-dir", default=None)
    stage.add_argument("--config", default=None)
    stage.add_argument("--yes", action="store_true")
    stage.add_argument("--dry-run", action="store_true")
    stage.set_defaults(func=cmd_stage)

    status = sub.add_parser("status", help="查看任务状态")
    status.add_argument("--task", default=None)
    status.add_argument("--task-dir", default=None)
    status.set_defaults(func=cmd_status)

    selftest = sub.add_parser("selftest", help="用临时仓库 dry-run 自检")
    selftest.add_argument("--keep", action="store_true")
    selftest.set_defaults(func=cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except PipelineError as exc:
        eprint(f"\n[ERROR] {exc}")
        return exc.code
    except KeyboardInterrupt:
        eprint("\n[中断]")
        return 130


if __name__ == "__main__":
    sys.exit(main())
