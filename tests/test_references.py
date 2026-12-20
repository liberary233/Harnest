import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from hub import artifacts, references, server
from hub.db import Store


class FileReferences(unittest.IsolatedAsyncioTestCase):
    def test_literals(self):
        raw = ':codex-file-citation{path="a.pdf" purpose="output"}'
        for text in [f"`{raw}`", f"```text\n{raw}\n```", f"`sample\n{raw}\n`",
                     "    "+raw, f"[{raw}](https://example.org)", ":unknown{path=\"a.pdf\"}",
                     ':codex-file-citation{path="x" path="y"}',raw[:-1]]:
            self.assertEqual(artifacts.display_text(text),text)
        self.assertEqual(list(artifacts.links(raw+" and `"+raw+"`")), [("link_open","a.pdf")])

    def test_future_format(self):
        with patch.dict(references.ADAPTERS, {"other-file":lambda a: references.Reference(a["target"])}):
            self.assertEqual(list(artifacts.links(':other-file{target="dir/a b.pdf"}')),
                             [("link_open","dir/a%20b.pdf")])

    def test_invalid(self):
        for p in ("https://example.org/docx", "javascript:code", "//host/share", "file://host/a"):
            self.assertFalse(list(artifacts.links(f':codex-file-citation{{path="{p}"}}')))

    async def test_live_and_history(self):
        message = {"sender":"future","content":':codex-file-citation{purpose="output" path="报告.pdf"}'}
        manager=server.ConnectionManager()
        ws=AsyncMock()
        await manager.connect(ws)
        await manager.broadcast(dict(type="turn_stream",room_id="r",data={"text":message["content"]}))
        await manager.broadcast(dict(type="message",room_id="r",data={"message":message}))
        received=ws.send_json.await_args.args[0]["data"]["message"]
        self.assertEqual(received,server.present_message(message))
        self.assertEqual(received["display_content"],manager.streams["r"]["text"])
        self.assertNotIn("display_content",message)

    async def test_download_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"test.db")
            repo=Path(tmp)/"project"
            repo.mkdir()
            path=repo/"中文 (v2) #1.docx"
            path.write_bytes(b"test")
            room=store.create_room("test","discuss","x",repo_path=str(repo))["id"]
            outside=Path(tmp)/"out.docx"
            outside.write_bytes(b"test")
            (repo/"link.docx").symlink_to(outside)
            with patch.object(server,"store",store):
                for raw in (f':codex-file-citation{{path="{path}"}}',f'[doc]({path.as_uri()})'):
                    m=store.add_message(room,"gpt",raw)
                    href=next(artifacts.links(raw))[1]
                    response=await server.message_artifact(room,m["id"],href)
                    self.assertEqual(Path(response.path),path.resolve())
                    self.assertIn("attachment",response.headers["content-disposition"])
                    with self.assertRaises(HTTPException):
                        await server.message_artifact(room,m["id"],"different.docx")
                for file in ("link.docx","../out.docx","missing.pdf"):
                    m=store.add_message(room,"gpt",f':codex-file-citation{{path="{file}"}}')
                    with self.assertRaises(HTTPException):
                        await server.message_artifact(room,m["id"],file)
