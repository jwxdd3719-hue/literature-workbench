"""Entry points for the Windows application and its frozen PDF worker."""

import sys


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--pdf-worker":
        from app.pdf.worker import main as pdf_worker
        del sys.argv[1]
        pdf_worker()
        return

    import argparse
    import ctypes
    import logging
    import os
    import secrets
    import socket
    import threading
    import time
    from pathlib import Path

    import uvicorn
    import webview
    from app.release_info import TITLE

    from app.desktop_server import desktop_app
    from app.desktop_profile import PROFILE_FOLDER

    class NativeDialogs:
        def choose(self, kind, suggested=""):
            options = {
                "folder": (webview.FileDialog.FOLDER, (), ""),
                "backup": (webview.FileDialog.SAVE, ("ZIP (*.zip)",), suggested),
                "zip": (webview.FileDialog.OPEN, ("ZIP (*.zip)",), ""),
            }
            if kind not in options:
                return None
            mode, types, filename = options[kind]
            result = window.create_file_dialog(mode, save_filename=filename, file_types=types)
            return result[0] if result else None

        def close(self):
            allowed.set()
            window.destroy()

    arguments = argparse.ArgumentParser()
    arguments.add_argument("--profile", type=Path)
    options = arguments.parse_args()
    profile = options.profile or Path(os.environ["LOCALAPPDATA"]) / PROFILE_FOLDER
    profile.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=profile / "desktop.log", encoding="utf-8", level=logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    token = secrets.token_urlsafe(32)
    allowed = threading.Event()

    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(desktop_app(profile, token), access_log=False, log_config=None,
                                                   host="127.0.0.1", port=port, http="h11", ws="none", loop="asyncio",
                                                   timeout_graceful_shutdown=15))
            service = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="workbench-local")
            service.start()
            try:
                deadline = time.monotonic() + 30
                while not server.started and service.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not server.started:
                    raise RuntimeError("Local service did not start")
                webview.settings["ALLOW_DOWNLOADS"] = True
                webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
                webview.settings["ALLOW_FILE_URLS"] = False
                window = webview.create_window(TITLE, f"http://127.0.0.1:{port}/desktop/connect?session={token}",
                                               js_api=NativeDialogs(), width=1440, height=950, min_size=(960, 650),
                                               background_color="#f5f6f8", text_select=True)

                def confirm():
                    try:
                        window.evaluate_js("window.workbenchClose ? window.workbenchClose() : window.pywebview.api.close()")
                    except webview.errors.WebViewException:
                        pass

                def closing():
                    if allowed.is_set():
                        return True
                    threading.Thread(target=confirm, daemon=True).start()
                    return False

                window.events.closing += closing
                webview.start(gui="edgechromium", storage_path=str(profile / "webview"))
            finally:
                server.should_exit = True
                service.join()
    except Exception:
        logging.exception("Desktop startup failed")
        ctypes.windll.user32.MessageBoxW(None, "文献工作台启动失败。请检查 Microsoft Edge WebView2 运行时及本地配置。"
                                        "\n排错日志位于桌面配置目录 desktop.log。", "文献工作台", 0x10)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
