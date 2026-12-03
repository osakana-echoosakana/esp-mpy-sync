"""Git および GitHub CLI (gh) を用いたバックアップ同期・リリース管理モジュール."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple

LogCallback = Callable[[str], None]


def _run_cmd(
    cmd: List[str],
    cwd: Path,
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    if log_cb:
        log_cb(f"$ {' '.join(cmd)}\n")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
    except FileNotFoundError:
        msg = f"[エラー] コマンドが見つかりません: {cmd[0]}\n"
        if log_cb:
            log_cb(msg)
        return False, msg

    output = ""
    if res.stdout:
        output += res.stdout
    if res.stderr:
        if output and not output.endswith("\n"):
            output += "\n"
        output += res.stderr

    if log_cb and output:
        log_cb(output if output.endswith("\n") else output + "\n")

    return res.returncode == 0, output


def check_tools_available() -> Tuple[bool, bool]:
    """git と gh がPATH上にあるかを返す."""
    return shutil.which("git") is not None, shutil.which("gh") is not None


def is_git_repo(repo_dir: Path) -> bool:
    return (repo_dir / ".git").exists()


def init_repo(
    repo_dir: Path,
    default_branch: str = "main",
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """指定ディレクトリをGitリポジトリとして初期化し、.gitignoreを整える."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    ok, out = _run_cmd(["git", "init", "-b", default_branch], cwd=repo_dir, log_cb=log_cb)
    if not ok:
        # 古い git で -b 非対応の場合のフォールバック
        ok, out = _run_cmd(["git", "init"], cwd=repo_dir, log_cb=log_cb)
    gitignore = repo_dir / ".gitignore"
    if ok and not gitignore.exists():
        gitignore.write_text(
            "# Temporary files\n*.tmp\n__pycache__/\n.DS_Store\nThumbs.db\n",
            encoding="utf-8",
        )
    return ok, out


def set_remote(
    repo_dir: Path,
    remote_url: str,
    remote_name: str = "origin",
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """リモートURLを設定（既存なら set-url、未設定なら add）."""
    ok_check, _ = _run_cmd(["git", "remote", "get-url", remote_name], cwd=repo_dir)
    if ok_check:
        return _run_cmd(["git", "remote", "set-url", remote_name, remote_url], cwd=repo_dir, log_cb=log_cb)
    return _run_cmd(["git", "remote", "add", remote_name, remote_url], cwd=repo_dir, log_cb=log_cb)


def get_status(repo_dir: Path, log_cb: Optional[LogCallback] = None) -> Tuple[bool, str]:
    return _run_cmd(["git", "status", "-sb"], cwd=repo_dir, log_cb=log_cb)


def commit_and_push(
    repo_dir: Path,
    message: str,
    files: Optional[List[Path]] = None,
    branch: str = "main",
    remote: str = "origin",
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """変更をステージ・コミットしてリモートへ push する."""
    if not is_git_repo(repo_dir):
        if log_cb:
            log_cb("[情報] Gitリポジトリではないため初期化します...\n")
        ok, out = init_repo(repo_dir, default_branch=branch, log_cb=log_cb)
        if not ok:
            return False, out

    if files:
        rel_files = []
        for f in files:
            try:
                rel_files.append(str(f.resolve().relative_to(repo_dir.resolve())))
            except ValueError:
                rel_files.append(str(f))
        ok, out = _run_cmd(["git", "add", "--"] + rel_files, cwd=repo_dir, log_cb=log_cb)
    else:
        ok, out = _run_cmd(["git", "add", "-A"], cwd=repo_dir, log_cb=log_cb)
    if not ok:
        return False, out

    # 変更があるか確認
    _, diff_out = _run_cmd(["git", "diff", "--cached", "--name-only"], cwd=repo_dir)
    if diff_out.strip():
        ok, out = _run_cmd(["git", "commit", "-m", message], cwd=repo_dir, log_cb=log_cb)
        if not ok:
            return False, out
    else:
        if log_cb:
            log_cb("[情報] コミット対象の新規変更はありません。そのまま push を試みます。\n")

    ok, out = _run_cmd(["git", "push", "-u", remote, branch], cwd=repo_dir, log_cb=log_cb)
    return ok, out


def pull_latest(
    repo_dir: Path,
    branch: str = "main",
    remote: str = "origin",
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """リモートから最新のバックアップデータを pull する."""
    return _run_cmd(["git", "pull", remote, branch], cwd=repo_dir, log_cb=log_cb)


def gh_auth_status(cwd: Path, log_cb: Optional[LogCallback] = None) -> Tuple[bool, str]:
    """GitHub CLI のログイン状態を確認する."""
    return _run_cmd(["gh", "auth", "status"], cwd=cwd, log_cb=log_cb)


def gh_create_repo(
    repo_dir: Path,
    repo_name: str,
    private: bool = True,
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """gh CLI で新規GitHubリポジトリを作成し、現在のディレクトリをリモート紐付けする."""
    if not is_git_repo(repo_dir):
        ok, out = init_repo(repo_dir, log_cb=log_cb)
        if not ok:
            return False, out
    visibility = "--private" if private else "--public"
    cmd = ["gh", "repo", "create", repo_name, visibility, "--source=.", "--remote=origin"]
    return _run_cmd(cmd, cwd=repo_dir, log_cb=log_cb)


def gh_upload_release(
    repo_dir: Path,
    tag: str,
    title: str,
    notes: str,
    asset_files: List[Path],
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """gh release create を使って大容量バイナリを GitHub Release にアップロードする."""
    cmd = ["gh", "release", "create", tag, "--title", title, "--notes", notes]
    cmd += [str(p) for p in asset_files if p.exists()]
    return _run_cmd(cmd, cwd=repo_dir, log_cb=log_cb)
