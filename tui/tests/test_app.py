import asyncio
import base64
import socket
import subprocess
from io import BytesIO

import pyperclip
import pytest
from PIL import Image

from tui import app as app_module
from tui.app import EXIT_DISCONNECTED, SERVER_DOWN_HINT, VIM_VIEW_PATH, WaCLIApp
from tui.models import Call, Message
from tui.utils import RUNTIME_DIR
from tui.widgets import (
    ComposeInput,
    EntryWidget,
    ImageViewer,
    MessageList,
    MessageModal,
    StatusBar,
)

from tui.tests.conftest import make_call, make_entries, make_message, png_bytes, wait_until


def loaded_stub(stub_server, texts=("one", "two", "three")):
    stub_server.entries = make_entries(
        *[
            make_message(id=i + 1, message_id=f"m{i + 1}", timestamp=1700000000 + i, text=text)
            for i, text in enumerate(texts)
        ]
    )
    return stub_server


async def test_initial_entries_rendered(stub_server):
    stub_server.entries = make_entries(
        make_message(id=1, message_id="m1", timestamp=100, text="first"),
        make_message(id=2, message_id="m2", timestamp=200, text="second"),
        make_call(timestamp=300),
    )
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.query(EntryWidget)) == 3)
        assert [type(e) for e in app.entries] == [Message, Message, Call]
        assert [e.timestamp for e in app.entries] == [100, 200, 300]
        assert app.selected_index == 2
        assert app.query(EntryWidget)[2].has_class("selected")


def painted_entries(app):
    compositor = app.screen._compositor
    rows = (compositor.get_widget_at(2, y) for y in range(app.screen.size.height))
    return [hit[0] for hit in rows if hit and isinstance(hit[0], EntryWidget)]


# Heights either side of the 50 entries, so both the scrolling and the fits-on-screen
# layouts are covered.
@pytest.mark.parametrize("height", [24, 40, 60])
async def test_initial_render_lands_at_bottom(stub_server, height):
    stub_server.entries = make_entries(
        *[
            make_message(id=i, message_id=f"m{i}", timestamp=1700000000 + i, text=f"msg {i}")
            for i in range(50)
        ]
    )
    app = WaCLIApp()
    async with app.run_test(size=(80, height)) as pilot:
        await wait_until(lambda: len(app.entries) == 50)
        await pilot.pause()
        message_list = app.query_one(MessageList)
        assert message_list.visible
        assert message_list.scroll_y == message_list.max_scroll_y
        assert app.selected_index == 49
        assert painted_entries(app)[-1].entry.text == "msg 49"


async def test_short_list_keeps_appended_entry_on_screen(stub_server):
    stub_server.entries = make_entries(
        *[
            make_message(id=i, message_id=f"m{i}", timestamp=1700000000 + i, text=f"msg {i}")
            for i in range(5)
        ]
    )
    app = WaCLIApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_until(lambda: len(app.entries) == 5)
        await pilot.pause()
        message_list = app.query_one(MessageList)
        assert message_list.scroll_y == 0

        stub_server.send_event(
            "message",
            make_message(id=6, message_id="m6", timestamp=1700000100, text="mine", is_from_me=True),
        )
        await wait_until(lambda: len(app.entries) == 6)
        await pilot.pause()
        assert message_list.region.contains_region(app.query(EntryWidget)[-1].region)


async def test_live_message_appends_and_follows(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)
        stub_server.send_event(
            "message", make_message(id=4, message_id="m4", timestamp=1700000100, text="fresh")
        )
        await wait_until(lambda: len(app.entries) == 4)
        assert app.entries[-1].text == "fresh"
        await wait_until(lambda: app.selected_index == 3)


async def test_live_call_appended(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)
        stub_server.send_event("call", make_call(timestamp=1700000200, caller_name="Bob"))
        await wait_until(lambda: len(app.entries) == 4)
        assert isinstance(app.entries[-1], Call)


async def test_message_updated_edit_and_delete(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.query(EntryWidget)) == 3)

        stub_server.send_event(
            "message_updated",
            make_message(
                id=2, message_id="m2", timestamp=1700000001, text="edited", original_text="two"
            ),
        )
        await wait_until(lambda: app.entries[1].is_edited)
        assert app.entries[1].text == "edited"
        assert "✎" in app.query(EntryWidget)[1].render()

        stub_server.send_event(
            "message_updated",
            make_message(
                id=3, message_id="m3", timestamp=1700000002, text="three", is_deleted=True
            ),
        )
        await wait_until(lambda: app.entries[2].is_deleted)
        assert "🗑" in app.query(EntryWidget)[2].render()


async def test_message_updated_unknown_id_ignored(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)
        stub_server.send_event("message_updated", make_message(message_id="nope", text="ghost"))
        stub_server.send_event(
            "message", make_message(id=4, message_id="m4", timestamp=1700000100, text="anchor")
        )
        await wait_until(lambda: len(app.entries) == 4)
        assert all(e.text != "ghost" for e in app.entries)


async def test_keyboard_navigation(stub_server):
    loaded_stub(stub_server, texts=("a", "b", "c", "d"))
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.query(EntryWidget)) == 4)
        assert app.selected_index == 3

        await pilot.press("k")
        assert app.selected_index == 2
        await pilot.press("j")
        assert app.selected_index == 3
        await pilot.press("j")
        assert app.selected_index == 3

        await pilot.press("g", "g")
        assert app.selected_index == 0
        await pilot.press("k")
        assert app.selected_index == 0

        await pilot.press("G")
        assert app.selected_index == 3
        assert app.query(EntryWidget)[3].has_class("selected")
        assert not app.query(EntryWidget)[2].has_class("selected")


async def test_compose_send_payload(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("enter")
        compose = app.query_one(ComposeInput)
        assert compose.has_class("visible")

        await pilot.press("h", "i")
        await pilot.press("enter")

        cmd = await stub_server.wait_for_command("send")
        assert cmd["chat_jid"] == "111@s.whatsapp.net"
        assert cmd["text"] == "hi"
        await wait_until(lambda: not compose.has_class("visible"))
        assert app.compose_mode is None


async def test_compose_reply_payload(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("r")
        await pilot.press("o", "k")
        await pilot.press("enter")

        cmd = await stub_server.wait_for_command("reply")
        assert cmd["message_id"] == "m3"
        assert cmd["sender_jid"] == "111@s.whatsapp.net"
        assert cmd["text"] == "ok"


async def test_compose_escape_cancels(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("enter")
        compose = app.query_one(ComposeInput)
        assert compose.has_class("visible")

        await pilot.press("escape")
        assert not compose.has_class("visible")
        assert app.compose_mode is None
        assert not any(cmd["action"] != "get_entries" for cmd in stub_server.commands)


async def test_open_in_vim_launches_kitty_overlay(stub_server, monkeypatch):
    loaded_stub(stub_server, texts=("one", "two", 'say <mention jid="9@s" name="Bob"/> hi'))
    monkeypatch.setenv("KITTY_WINDOW_ID", "7")
    launched: list[list[str]] = []

    def fake_run(command, **kwargs):
        launched.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("v")

        assert launched == [
            [
                "kitty",
                "@",
                "launch",
                "--type=overlay",
                "--next-to",
                "id:7",
                "--title",
                "wacli: Alice",
                "vim",
                "-M",
                "-n",
                str(VIM_VIEW_PATH),
            ]
        ]
        assert VIM_VIEW_PATH.read_text() == "say @Bob hi\n"


async def test_open_in_vim_ignores_calls(stub_server, monkeypatch):
    stub_server.entries = make_entries(make_call(timestamp=300))
    monkeypatch.setenv("KITTY_WINDOW_ID", "7")
    launched = []
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: launched.append(command))
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 1)

        await pilot.press("v")
        assert launched == []


def stub_clipboard(monkeypatch, image: bytes):
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=image, stderr=b"")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: completed)


async def test_send_image_confirms_without_dismissing_preview(stub_server, monkeypatch):
    loaded_stub(stub_server)
    image = png_bytes()
    stub_clipboard(monkeypatch, image)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("I")
        await wait_until(lambda: bool(app.query(ImageViewer)))
        await pilot.pause()
        viewer = app.query_one(ImageViewer)
        assert "Send this image to Alice?" in viewer.prompt

        await pilot.press("y")
        cmd = await stub_server.wait_for_command("send_image")
        assert base64.b64decode(cmd["image_data"]) == image
        await wait_until(lambda: not app.query(ImageViewer))


async def test_send_image_cancelled(stub_server, monkeypatch):
    loaded_stub(stub_server)
    stub_clipboard(monkeypatch, png_bytes())
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("I")
        await wait_until(lambda: bool(app.query(ImageViewer)))
        await pilot.pause()

        await pilot.press("n")
        await wait_until(lambda: not app.query(ImageViewer))
        assert app.pending_image_chat is None
        assert all(cmd["action"] != "send_image" for cmd in stub_server.commands)


async def test_view_image_message_opens_inline_viewer(stub_server):
    loaded_stub(stub_server)
    stub_server.entries["entries"][2]["message"]["media_file"] = "pic.png"
    stub_server.entries["entries"][2]["message"]["text"] = "a caption"
    stub_server.media["pic.png"] = png_bytes()
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("H")
        await wait_until(lambda: bool(app.query(ImageViewer)))
        viewer = app.query_one(ImageViewer)
        assert viewer.caption == "a caption"
        assert viewer.prompt is None
        assert not app.query_one(MessageModal).has_class("visible")

        await pilot.pause()
        await pilot.press("escape")
        await wait_until(lambda: not app.query(ImageViewer))


def stub_xclip(monkeypatch) -> list[list[str]]:
    commands = []

    def fake_run(command, **kwargs):
        assert kwargs["input"].startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(BytesIO(kwargs["input"])) as image:
            image.load()
            assert image.format == "PNG"
        commands.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return commands


def image_entry(stub_server, filename: str, text: str) -> None:
    loaded_stub(stub_server)
    stub_server.entries["entries"][2]["message"]["media_file"] = filename
    stub_server.entries["entries"][2]["message"]["text"] = text
    stub_server.media[filename] = png_bytes()


def stub_copy_menu(monkeypatch, selection="Copy image", returncode=0):
    calls = []

    class Process:
        async def communicate(self, menu):
            calls.append(menu)
            return selection.encode(), b""

    Process.returncode = returncode

    async def fake_exec(*args, **kwargs):
        assert args == ("rofi", "-dmenu", "-i", "-p", "Copy")
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


@pytest.mark.parametrize("extension", ["png", "jpg"])
async def test_yank_image_puts_png_data_on_the_clipboard(stub_server, monkeypatch, extension):
    menu_calls = stub_copy_menu(monkeypatch)
    filename = f"yank-caption.{extension}"
    image_entry(stub_server, filename, "a caption")
    if extension == "jpg":
        jpeg = BytesIO()
        with Image.open(BytesIO(png_bytes())) as image:
            image.convert("RGB").save(jpeg, format="JPEG")
        stub_server.media[filename] = jpeg.getvalue()
    local = RUNTIME_DIR / filename
    local.unlink(missing_ok=True)
    commands = stub_xclip(monkeypatch)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("y")
        await wait_until(lambda: bool(commands))

    assert commands[0] == [
        "xclip",
        "-selection",
        "clipboard",
        "-t",
        "image/png",
        "-i",
    ]
    assert local.read_bytes() == stub_server.media[filename]
    assert menu_calls == [b"Copy image\nCopy text"]


@pytest.mark.parametrize("text", ["", "  \n "])
async def test_yank_uncaptioned_image_copies_png_data(stub_server, monkeypatch, text):
    menu_calls = stub_copy_menu(monkeypatch)
    image_entry(stub_server, "yank-bare.png", text)
    local = RUNTIME_DIR / "yank-bare.png"
    local.unlink(missing_ok=True)
    commands = stub_xclip(monkeypatch)
    app = WaCLIApp()
    notifications = []
    monkeypatch.setattr(app, "notify", lambda message, **kwargs: notifications.append(message))
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("y")
        await wait_until(lambda: bool(commands))

    assert commands[0] == ["xclip", "-selection", "clipboard", "-t", "image/png", "-i"]
    assert menu_calls == []
    assert "Copied image" in notifications


async def test_yank_image_reuses_the_cached_download(stub_server, monkeypatch):
    stub_copy_menu(monkeypatch)
    image_entry(stub_server, "yank-cached.png", "")
    (RUNTIME_DIR / "yank-cached.png").write_bytes(png_bytes())
    commands = stub_xclip(monkeypatch)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("y")
        await wait_until(lambda: bool(commands))

    assert all(cmd["action"] != "get_media" for cmd in stub_server.commands)


@pytest.mark.parametrize(
    "selection,returncode,expected",
    [
        ("Copy text", 0, ["a caption"]),
        ("", 1, []),
    ],
)
async def test_yank_image_text_or_cancel(stub_server, monkeypatch, selection, returncode, expected):
    image_entry(stub_server, "yank-choice.png", "a caption")
    menu_calls = stub_copy_menu(monkeypatch, selection, returncode)
    commands = stub_xclip(monkeypatch)
    copied = []
    monkeypatch.setattr(pyperclip, "copy", copied.append)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)
        await pilot.press("y")
        await wait_until(lambda: bool(menu_calls))
        await pilot.pause()

    assert copied == expected
    assert commands == []
    assert all(cmd["action"] != "get_media" for cmd in stub_server.commands)


async def test_yank_video_message_still_copies_text(stub_server, monkeypatch):
    loaded_stub(stub_server)
    stub_server.entries["entries"][2]["message"]["media_file"] = "clip.mp4"
    stub_server.entries["entries"][2]["message"]["text"] = "watch this"
    commands = stub_xclip(monkeypatch)
    copied = []
    monkeypatch.setattr(pyperclip, "copy", copied.append)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("y")
        await wait_until(lambda: bool(copied))

    assert copied == ["watch this"]
    assert commands == []


async def test_view_message_modal_titles_the_border_with_sender_and_group(stub_server):
    stub_server.entries = make_entries(
        make_message(id=1, message_id="m1", timestamp=100, text="direct"),
        make_message(
            id=2,
            message_id="m2",
            timestamp=200,
            text="in a group",
            chat_name="Family",
            sender_name="Bob",
            is_group=True,
        ),
    )
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 2)

        await pilot.press("H")
        modal = app.query_one(MessageModal)
        assert modal.has_class("visible")
        assert "Bob" in modal.border_title
        assert "Family" in modal.border_title

        await pilot.press("escape")
        await pilot.press("k", "H")
        assert "Alice" in modal.border_title
        assert "Family" not in modal.border_title


async def test_search(stub_server):
    loaded_stub(stub_server, texts=("apple pie", "banana", "apple juice"))
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("slash")
        await pilot.press("a", "p", "p", "l", "e")
        await pilot.press("enter")

        assert app.search_matches == [0, 2]
        assert app.selected_index == 2
        assert "2/2 for 'apple'" in str(app.query_one(StatusBar).render())

        await pilot.press("n")
        assert app.selected_index == 0
        await pilot.press("N")
        assert app.selected_index == 2

        await pilot.press("escape")
        assert app.search_matches == []
        assert str(app.query_one(StatusBar).render()).strip() == ""


async def test_socket_uses_tcp_keepalive(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)
        sock = app.socket_writer.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 60


async def test_disconnect_exits_for_restart(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)
        stub_server.drop_clients()
        await wait_until(lambda: app.return_code == EXIT_DISCONNECTED)


async def test_refused_connection_points_at_bumping_whatsmeow(monkeypatch):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        refused_addr = unused.getsockname()
    monkeypatch.setattr(app_module, "SERVER_ADDR", refused_addr)
    app = WaCLIApp()
    async with app.run_test():
        await wait_until(lambda: app.return_code == EXIT_DISCONNECTED)
        assert SERVER_DOWN_HINT in app._exit_renderables[0]


async def test_compose_send_targets_chat_pinned_when_box_opened(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("enter")
        stub_server.send_event(
            "message",
            make_message(
                id=4,
                message_id="m4",
                timestamp=1700000100,
                chat_jid="999@s.whatsapp.net",
                chat_name="Carol",
                sender_jid="999@s.whatsapp.net",
                sender_name="Carol",
                text="interrupting",
            ),
        )
        await wait_until(lambda: len(app.entries) == 4)
        assert app.selected_index == 2

        await pilot.press("h", "i")
        await pilot.press("enter")

        cmd = await stub_server.wait_for_command("send")
        assert cmd["chat_jid"] == "111@s.whatsapp.net"
        assert cmd["text"] == "hi"


async def test_compose_reply_quotes_message_pinned_when_box_opened(stub_server):
    loaded_stub(stub_server)
    app = WaCLIApp()
    async with app.run_test() as pilot:
        await wait_until(lambda: len(app.entries) == 3)

        await pilot.press("r")
        stub_server.send_event(
            "message",
            make_message(
                id=4,
                message_id="m4",
                timestamp=1700000100,
                chat_jid="999@s.whatsapp.net",
                chat_name="Carol",
                sender_jid="999@s.whatsapp.net",
                sender_name="Carol",
                text="interrupting",
            ),
        )
        await wait_until(lambda: len(app.entries) == 4)

        await pilot.press("o", "k")
        await pilot.press("enter")

        cmd = await stub_server.wait_for_command("reply")
        assert cmd["chat_jid"] == "111@s.whatsapp.net"
        assert cmd["message_id"] == "m3"
        assert cmd["sender_jid"] == "111@s.whatsapp.net"
        assert cmd["text"] == "ok"
