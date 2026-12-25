"""Gradio ``share=True`` helpers: keep the frpc tunnel binary executable, fail loudly.

Gradio downloads its FRP tunnel client to ``huggingface_hub.constants.HF_HOME /
gradio/frpc``. If HF_HOME points at Google Drive (FUSE, no executable bit), the
binary cannot be executed, Gradio swallows the ``PermissionError`` and only prints
"Could not create share link". We (a) move the binary folder to local disk when the
current one cannot hold executables and (b) raise :class:`ShareLinkError` when
``share=True`` produced no public URL.

This is still Gradio's own official share tunnel -- no ngrok/cloudflared/SSH.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from oral_coach.paths import is_on_google_drive


class ShareLinkError(RuntimeError):
    """``share=True`` was requested but Gradio did not create a public link."""


def default_local_frpc_dir() -> Path:
    if Path("/content").is_dir():
        return Path("/content/gradio_frpc")
    return Path(tempfile.gettempdir()) / "oral_coach_gradio_frpc"


def folder_supports_executables(folder: str | Path) -> bool:
    """Create a tiny script in ``folder`` and check the +x bit survives (False on Drive)."""
    folder = Path(folder)
    if is_on_google_drive(folder):
        return False
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".exec_probe_", dir=str(folder))
        os.close(fd)
        try:
            os.chmod(name, os.stat(name).st_mode | stat.S_IEXEC)
            return os.access(name, os.X_OK)
        finally:
            os.unlink(name)
    except OSError:
        return False


def prepare_share_binary(
    *,
    tunneling: Any | None = None,
    blocks_module: Any | None = None,
    local_dir: str | Path | None = None,
) -> Path | None:
    """Ensure Gradio's frpc binary folder can hold executables; relocate it if not.

    Returns the folder in use (``None`` if gradio is unavailable).
    """
    if tunneling is None:
        try:
            from gradio import tunneling as tunneling  # type: ignore[import-not-found,no-redef]
        except Exception:
            return None
    current = Path(getattr(tunneling, "BINARY_FOLDER"))
    binary_path = Path(getattr(tunneling, "BINARY_PATH"))
    if folder_supports_executables(current):
        # A previous run may have left a non-executable copy behind.
        if binary_path.exists() and not os.access(binary_path, os.X_OK):
            try:
                os.chmod(binary_path, binary_path.stat().st_mode | stat.S_IEXEC)
            except OSError:
                pass
        return current

    target = Path(local_dir) if local_dir is not None else default_local_frpc_dir()
    target.mkdir(parents=True, exist_ok=True)
    new_path = target / binary_path.name
    setattr(tunneling, "BINARY_FOLDER", target)
    setattr(tunneling, "BINARY_PATH", str(new_path))
    if blocks_module is None:
        try:
            from gradio import blocks as blocks_module  # type: ignore[import-not-found,no-redef]
        except Exception:
            blocks_module = None
    if blocks_module is not None:
        # gradio.blocks imported these names by value for its error messages.
        for name, value in (("BINARY_FOLDER", target), ("BINARY_PATH", str(new_path))):
            if hasattr(blocks_module, name):
                setattr(blocks_module, name, value)
    print(f"ℹ️ Gradio share 隧道程序目录 {current} 不支持可执行文件（Google Drive？），已改用本地目录 {target}")
    return target


def require_share_url(demo: Any, share: bool) -> str | None:
    """Raise a clear Chinese error if ``share=True`` but Gradio has no public URL."""
    share_url = getattr(demo, "share_url", None)
    if share and not share_url:
        folder = ""
        try:
            from gradio import tunneling  # type: ignore[import-not-found]

            folder = str(tunneling.BINARY_FOLDER)
        except Exception:
            pass
        raise ShareLinkError(
            "❌ Gradio share 公网链接创建失败（share=True 但没有拿到 *.gradio.live 地址）。\n"
            "本地服务已经启动，但手机/外部浏览器无法访问。常见原因：\n"
            f"  1. frpc 隧道程序目录不可执行（当前：{folder or '未知'}；不要把 HF_HOME 放在 Google Drive 上）；\n"
            "  2. Colab 到 gradio.live 的网络暂时不通（稍后重跑本格，或查看 https://status.gradio.app）；\n"
            "  3. 上方日志里 Gradio 打印的具体原因（Could not create share link ...）。\n"
            "修复后重新运行第 4 格即可；不要改用 ngrok / cloudflared / SSH 等第三方隧道。"
        )
    return share_url
