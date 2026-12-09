# -*- coding: utf-8 -*-
"""Schierke 硬钩子调度器（兼容 Qoder 与 Antigravity）。

由确定性 Hooks 的事件触发，事件触发就执行脚本，不依赖模型自觉：

- SessionStart：拉取项目必读记忆（bootstrap）并注入会话上下文
- Stop / SessionEnd / TaskCompleted：
  - Antigravity（带 transcriptPath）：提取本轮「问题/诉求」与「处理结果」生成结构化任务总结上报（对齐 OpenCode 格式）
  - Qoder 或无 transcriptPath：回退到 mymem_autoreport.py 上报 git 代码改动

用法：
    Qoder：      python mymem_qoder_hook.py --agent qoder
    Antigravity：python mymem_qoder_hook.py --event Stop --agent antigravity
    本地测试：   python mymem_qoder_hook.py --event Stop --agent antigravity --dry-run < sample_payload.json

项目名解析顺序：--project > 环境变量 MYMEM_PROJECT > 当前项目目录名。
本脚本永不阻塞（始终退出码 0），上报失败不影响 Agent 流程。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime

# 钩子的 stdout 由宿主按 UTF-8 解析；Windows 控制台默认 GBK 会把中文写成非 UTF-8 字节，
# 导致 Qoder/Antigravity 解不出注入内容、钩子等于白跑，这里强制 UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

LOG_PATH = os.path.join(tempfile.gettempdir(), "mymem_qoder_hook.log")
STATE_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "antigravity-mymem")
STATE_FILE = os.path.join(STATE_DIR, "state.json")

REPORT_EVENTS = {"Stop", "SessionEnd", "TaskCompleted"}
BOOTSTRAP_EVENTS = {"SessionStart"}
AGENT_ANTIGRAVITY = "antigravity"
TERMINATION_NORMAL = "NO_TOOL_CALL"
CATEGORY_CONTEXT = "context"

MIN_ASSISTANT_CHARS = 40
MAX_USER_CHARS = 600
MAX_SUMMARY_CHARS = 6000
MAX_GIT_LINES = 10

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def log_line(msg: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass


def read_stdin() -> dict:
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


def git_cmd(args: list[str], cwd: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            cwd=cwd or None,
            timeout=15,
            encoding="utf-8",
            errors="replace",
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return ""


def git_toplevel(path: str) -> str:
    return git_cmd(["rev-parse", "--show-toplevel"], path)


def has_child_git_repos(cwd: str) -> bool:
    """判断目录是否为多仓库工作区根目录（如 IOT/ 下含多个子仓库）。"""
    try:
        for name in os.listdir(cwd):
            p = os.path.join(cwd, name)
            if os.path.isdir(p) and not name.startswith(".") and os.path.exists(os.path.join(p, ".git")):
                return True
    except Exception:
        pass
    return False


def discover_repos(cwd: str) -> list[str]:
    """返回要上报的 git 仓库路径列表。"""
    if not cwd:
        return []
    if os.path.exists(os.path.join(cwd, ".git")):
        return [os.path.normpath(cwd)]
    repos = []
    try:
        for name in sorted(os.listdir(cwd)):
            p = os.path.join(cwd, name)
            if os.path.isdir(p) and not name.startswith(".") and os.path.exists(os.path.join(p, ".git")):
                repos.append(p)
    except Exception:
        pass
    if repos:
        return repos
    top = git_toplevel(cwd)
    return [top] if top else [cwd]


def repo_name(path: str) -> str:
    if not path:
        return ""
    norm = os.path.normpath(path)
    # 自身是 git 仓库或多仓库父目录时，直接使用当前目录名，避免向上穿透误归类到父级目录
    if os.path.exists(os.path.join(norm, ".git")) or has_child_git_repos(norm):
        return os.path.basename(norm)
    return os.path.basename(git_toplevel(norm) or norm)


def resolve_project(arg_project: str, cwd: str) -> str:
    if arg_project:
        return arg_project
    env = os.environ.get("MYMEM_PROJECT", "")
    if env:
        return env
    return repo_name(cwd) if cwd else ""


def read_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(state: dict) -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def redact(text: str) -> str:
    """上报前脱敏，避免口令、Token、私钥写入远端记忆库。"""
    if not text:
        return text
    text = re.sub(r"\b(sk|pk)-[A-Za-z0-9_-]{16,}", r"\1-***", text)
    text = re.sub(
        r"(PGPASSWORD|MYSQL_PWD|password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key)\s*[:=]\s*[\"']?[^\s\"',;)]{6,}",
        r"\1=***",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"(Bearer\s+)[A-Za-z0-9._-]{16,}", r"\1***", text, flags=re.IGNORECASE)
    text = re.sub(r"\b[0-9a-f]{32,}\b", "***", text, flags=re.IGNORECASE)
    text = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
        "***",
        text,
    )
    return text


def clean_user_text(raw: str) -> str:
    """从 Antigravity USER_INPUT 文本中提取纯用户诉求。"""
    if not raw:
        return ""
    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", raw)
    if m:
        return m.group(1).strip()
    cleaned = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", "", raw)
    cleaned = re.sub(r"<CONTEXT_SUMMARY>[\s\S]*?</CONTEXT_SUMMARY>", "", cleaned)
    cleaned = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", "", cleaned)
    return cleaned.strip()


def extract_turn_from_transcript(transcript_path: str, fallback_user: str = "") -> tuple[int, str, str]:
    """从 transcript.jsonl 提取本轮的 (step_index, user_request, assistant_reply)。"""
    if not transcript_path or not os.path.isfile(transcript_path):
        return -1, "", ""
    rows: list[dict] = []
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return -1, "", ""

    if not rows:
        return -1, "", ""

    # 找到最后一条 USER_INPUT，确定本轮起点
    last_user_idx = -1
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get("type") == "USER_INPUT":
            last_user_idx = i
            break

    user_text = ""
    if last_user_idx >= 0:
        user_text = clean_user_text(str(rows[last_user_idx].get("content") or ""))
    if not user_text:
        user_text = clean_user_text(fallback_user)

    # 在本轮范围内取最后一条非空 PLANNER_RESPONSE（优先无 tool_calls 的最终答复）
    turn_rows = rows[last_user_idx + 1:] if last_user_idx >= 0 else rows[-20:]
    best_step = -1
    best_reply = ""
    fallback_step = -1
    fallback_reply = ""
    for r in turn_rows:
        if r.get("type") != "PLANNER_RESPONSE":
            continue
        content = str(r.get("content") or "").strip()
        if not content:
            continue
        sidx = int(r.get("step_index") or 0)
        fallback_step, fallback_reply = sidx, content
        if not r.get("tool_calls"):
            best_step, best_reply = sidx, content

    if best_reply:
        return best_step, user_text, best_reply
    return fallback_step, user_text, fallback_reply


def collect_brief_git(cwd: str) -> str:
    """收集简短的 git 改动摘要（仅作补充，不喧宾夺主）。"""
    if not cwd or not os.path.isdir(cwd):
        return ""
    if not os.path.exists(os.path.join(cwd, ".git")):
        return ""
    branch = git_cmd(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    status = git_cmd(["status", "-s"], cwd)
    recent = git_cmd(["log", "-1", "--since=15 minutes ago", "--oneline"], cwd)
    if not status and not recent:
        return ""
    lines = []
    if branch:
        lines.append("分支：`%s`" % branch)
    if status:
        st_lines = status.splitlines()
        shown = st_lines[:MAX_GIT_LINES]
        extra = "（另有 %d 个文件）" % (len(st_lines) - MAX_GIT_LINES) if len(st_lines) > MAX_GIT_LINES else ""
        lines.append("工作区改动（%d 个文件）%s：\n```\n%s\n```" % (len(st_lines), extra, "\n".join(shown)))
    if recent:
        lines.append("最新提交：`%s`" % recent)
    return "\n".join(lines)


def do_turn_report(project: str, agent: str, cwd: str, payload: dict, dry_run: bool = False) -> bool:
    """Antigravity 对话任务总结上报（对齐 OpenCode 格式）。返回 True 表示已处理。"""
    transcript_path = str(payload.get("transcriptPath") or "")
    if not transcript_path or not os.path.isfile(transcript_path):
        return False

    # 非正常结束或仍有后台任务未完结时跳过，避免发半成品
    term_reason = str(payload.get("terminationReason") or "")
    if term_reason and term_reason != TERMINATION_NORMAL:
        log_line("[%s] skip turn_report reason=%s" % (datetime.now().isoformat(timespec="seconds"), term_reason))
        return True
    if payload.get("fullyIdle") is False:
        log_line("[%s] skip turn_report fullyIdle=false" % datetime.now().isoformat(timespec="seconds"))
        return True

    conv_id = str(payload.get("conversationId") or transcript_path)
    step_idx, user_text, reply_text = extract_turn_from_transcript(
        transcript_path, fallback_user=str(payload.get("lastUserInput") or "")
    )
    if step_idx < 0 or not reply_text:
        return True

    state = read_state()
    last_reported = int((state.get(conv_id) or {}).get("last_step_index", -1))
    if not dry_run and step_idx <= last_reported:
        return True

    if len(reply_text) < MIN_ASSISTANT_CHARS:
        if not dry_run:
            state[conv_id] = {"last_step_index": step_idx, "at": datetime.now().isoformat(timespec="seconds")}
            write_state(state)
        return True

    sections: list[str] = []
    if user_text:
        sections.append("### 问题/诉求\n%s" % user_text[:MAX_USER_CHARS])
    sections.append("### 处理结果\n%s" % reply_text)

    brief_git = collect_brief_git(cwd)
    if brief_git:
        sections.append("### 代码改动\n%s" % brief_git)

    content = redact("\n\n".join(sections))[:MAX_SUMMARY_CHARS]
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    title = "任务总结 %s" % stamp

    from mymem_hook import TOKEN, URL, system_identity

    body = {
        "project": project,
        "agent": agent,
        "system": system_identity(),
        "memories": [{
            "category": CATEGORY_CONTEXT,
            "title": title,
            "content": content,
            "tags": [agent, "auto-report"],
        }],
    }
    if dry_run:
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return True

    req = urllib.request.Request(
        URL + "/api/v1/ingest",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            **({"Authorization": "Bearer " + TOKEN} if TOKEN else {}),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    state[conv_id] = {"last_step_index": step_idx, "at": datetime.now().isoformat(timespec="seconds")}
    write_state(state)
    log_line("[%s] turn_report project=%s step=%d created=%d merged=%d chars=%d" % (
        datetime.now().isoformat(timespec="seconds"),
        project, step_idx, len(result.get("created", [])), len(result.get("merged", [])), len(content),
    ))
    return True


def do_report(project: str, agent: str, cwd: str) -> None:
    """回退模式：通过 mymem_autoreport.py 上报 git 代码改动。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mymem_autoreport.py")
    repos = discover_repos(cwd)
    for rpath in repos:
        pname = repo_name(rpath) or project
        cmd = [sys.executable, script, "--project", pname, "--agent", agent, "--cwd", rpath]
        res = subprocess.run(
            cmd, cwd=rpath, timeout=120,
            capture_output=True, encoding="utf-8", errors="replace",
        )
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        log_line("[%s] autoreport project=%s rc=%d out=%s err=%s" % (
            datetime.now().isoformat(timespec="seconds"),
            pname, res.returncode, out or "empty", err or "empty",
        ))


def do_bootstrap(project: str, agy: bool) -> None:
    from mymem_hook import TOKEN, URL
    url = "%s/api/v1/bootstrap?project=%s&limit=20" % (
        URL, urllib.parse.quote(project))
    headers = {"Authorization": "Bearer " + TOKEN} if TOKEN else {}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.load(resp)
    except Exception as e:
        text = "（Schierke bootstrap 获取失败：%s）" % e
    else:
        lines = ["# Schierke 项目必读记忆（%s）" % project,
                 "以下为该项目的约定与有效决策，务必遵守：", ""]
        for it in body.get("must_read", []):
            tags = it.get("tags") or []
            if "rule" in tags:
                lines.append("- 【规则·务必遵守】%s：%s" % (it.get("title"), it.get("content")))
            else:
                lines.append("- [%s] %s：%s" % (it.get("category"), it.get("title"), it.get("content")))
        if not body.get("must_read"):
            lines.append("（暂无）")
        text = "\n".join(lines)

    if agy:
        print(json.dumps({"injectSteps": [
            {"systemMessage": {"systemMessage": text}}]}, ensure_ascii=False))
    else:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }}, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="Schierke 硬钩子调度器")
    parser.add_argument("--project", default="")
    parser.add_argument("--agent", default="qoder")
    parser.add_argument("--event", default="",
                        help="事件名（Antigravity 经命令行传入；Qoder 在 stdin）")
    parser.add_argument("--dry-run", action="store_true",
                        help="仅打印将要上报的内容，不实际发送")
    args = parser.parse_args()

    payload = read_stdin()
    event = args.event or payload.get("hook_event_name", "")
    agy = bool(args.event)  # 事件名来自命令行 → Antigravity 协议
    cwd = payload.get("cwd", "")
    if not cwd and payload.get("workspacePaths"):
        cwd = payload["workspacePaths"][0]
    project = resolve_project(args.project, cwd)
    log_line("[%s] event=%s agent=%s project=%s cwd=%s keys=%s" % (
        datetime.now().isoformat(timespec="seconds"),
        event or "?", args.agent, project or "?", cwd or "?",
        ",".join(sorted(payload.keys())) or "no-stdin"))
    if not project:
        if agy and event == "Stop" and not args.dry_run:
            print('{"decision": "stop"}')
        return 0

    if event in BOOTSTRAP_EVENTS:
        do_bootstrap(project, agy)
    elif event in REPORT_EVENTS:
        try:
            handled = False
            if args.agent == AGENT_ANTIGRAVITY or payload.get("transcriptPath"):
                handled = do_turn_report(project, args.agent, cwd, payload, dry_run=args.dry_run)
            if not handled and not args.dry_run:
                do_report(project, args.agent, cwd)
        except Exception as e:
            log_line("[%s] report_error=%s" % (datetime.now().isoformat(timespec="seconds"), e))
        if agy and event == "Stop" and not args.dry_run:
            print('{"decision": "stop"}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
