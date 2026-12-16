"""Exercise the portable Lite evidence helper on synthetic, local inputs."""
from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import shutil
import zipfile

from PIL import Image
import pytest

from umeko.archives import seven_zip_binary
from umeko.skills.file_tools import archive_tool, file_operate
from umeko.skills.script_runner import run_skill_script

PACK = "doc-image-qc-lite"
SOURCE = Path(__file__).resolve().parents[1] / "skillhub" / PACK
DOCUMENT = """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xmlns:r="urn:rels" xmlns:a="urn:drawing" xmlns:wp="urn:worddrawing" xmlns:mc="urn:compat" xmlns:v="urn:vml">
    <w:body>{}</w:body></w:document>"""


@pytest.fixture
def session(tmp_path, monkeypatch):
    library = tmp_path / "skills"
    shutil.copytree(SOURCE, library / PACK)
    monkeypatch.setenv("UMEKO_SKILL_DIR", str(library))
    root = tmp_path / "test_session"
    for directory in ("attachments", "workspace", "generate"):
        (root / directory).mkdir(parents=True)
    return root


def evidence(root, **args):
    result = run_skill_script(PACK, "screenshot_evidence.py", json.dumps(args),
                              session_root=root, workdir=root / "generate")
    assert not list((root / "generate").iterdir())
    return result


def png(size):
    data = BytesIO()
    with Image.new("RGB", size, "white") as image:
        image.putpixel((1, 1), (0, 0, 0))
        image.save(data, "PNG")
    return data.getvalue()


def test_document_to_image_order_including_missing_screenshot_and_floating_table(session):
    try:
        seven_zip_binary()
    except ValueError as exc:
        pytest.skip(str(exc))
    body = """
    <w:p><w:r><w:t>选择更新，</w:t><w:t>如下图所示</w:t></w:r></w:p>
    <w:p><w:pict><v:imagedata r:id="icon"/></w:pict><w:t>注意</w:t></w:p>
    <w:p><w:t>步骤二见下图</w:t></w:p>
    <w:p><w:t>步骤三</w:t></w:p>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>界面</w:t>
    <mc:AlternateContent><mc:Choice><wp:anchor><a:blip r:embed="ui"/></wp:anchor></mc:Choice>
    <mc:Fallback><v:imagedata r:id="ui"/></mc:Fallback></mc:AlternateContent>
    <w:t>继续</w:t><wp:inline><a:blip r:embed="ui"/></wp:inline></w:r></w:p></w:tc></w:tr></w:tbl>
    <w:p><a:blip r:link="linked"/><a:blip r:embed="missing"/><a:blip r:embed="absent"/></w:p>
    """
    rels = """<Relationships>
    <Relationship Id="ui" Target="media/image1.png"/>
    <Relationship Id="icon" Target="media/image7.png"/>
    <Relationship Id="linked" Target="https://example.test/ignore" TargetMode="External"/>
    <Relationship Id="missing" Target="media/not-there.png"/>
    </Relationships>"""
    with zipfile.ZipFile(session / "attachments/guide.docx", "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", DOCUMENT.format(body))
        archive.writestr("word/_rels/document.xml.rels", rels)
        archive.writestr("word/media/image1.png", png((750, 600)))
        archive.writestr("word/media/image7.png", png((20, 20)))
        archive.writestr("word/header1.xml", "<header/>")
        archive.writestr("word/footer1.xml", "<footer/>")
    assert "已复制" in file_operate("cp", "attachments/guide.docx", "workspace/guide.zip", root=session)
    assert "document.xml" in archive_tool("list", "workspace/guide.zip", root=session)
    assert "已解压" in archive_tool("extract", "workspace/guide.zip", root=session)
    result = json.loads(evidence(session, docx_dir="workspace/guide"))
    assert result["excluded_header_footer"] == ["footer1.xml", "header1.xml"]
    first, icon, missing, step, table, unresolved = result["paragraphs"]
    assert first["items"] == ["选择更新，如下图所示"]
    assert "WARN" in first["warning"] and "提示图标" in first["warning"]
    assert icon["items"][0]["placement"] == "vml" and icon["items"][0]["image"].endswith("image7.png")
    assert missing["warning"].startswith("WARN") and "未紧跟" in missing["warning"]
    assert step["p"] == 4 and "warning" not in step
    label, anchor, action, inline = table["items"]
    assert (label, action, anchor["placement"], inline["placement"]) == ("界面", "继续", "anchor", "inline")
    assert anchor["image"] == inline["image"] == "workspace/guide/word/media/image1.png"
    assert all(ref["warning"].startswith("WARN") and "image" not in ref for ref in unresolved["items"])


def test_page_boundary_does_not_drop_a_reference(session):
    word = session / "workspace/guide/word"
    (word / "_rels").mkdir(parents=True)
    (word / "media").mkdir()
    (word / "media/view.png").write_bytes(png((600, 400)))
    (word / "_rels/document.xml.rels").write_text(
        '<Relationships><Relationship Id="r1" Target="media/view.png"/></Relationships>', encoding="utf-8"
    )
    body = "<w:p><w:t>" + "文" * 7900 + '如下图</w:t></w:p><w:p><a:blip r:embed="r1"/></w:p>'
    (word / "document.xml").write_text(DOCUMENT.format(body), encoding="utf-8")
    first = json.loads(evidence(session, docx_dir="workspace/guide"))
    assert first["next_start"] == 2 and "warning" not in first["paragraphs"][0]
    second = json.loads(evidence(session, docx_dir="workspace/guide", start=first["next_start"]))
    assert second["next_start"] is None
    assert second["paragraphs"][0]["items"][0]["image"].endswith("view.png")


def test_nearest_neighbour_view_is_separate_and_bounded(session):
    path = session / "attachments/source"
    original = png((640, 480))
    path.write_bytes(original)
    for scale, extra, size in [(3, {}, (1920, 1440)), (5, {"box": [1, 1, 3, 2]}, (10, 5))]:
        result = json.loads(evidence(session, image_path="attachments/source", scale=scale, **extra))
        assert result["view"].startswith("workspace/qc-view-")
        with Image.open(session / result["view"]) as view:
            assert view.size == size
            if extra:
                assert view.getpixel((4, 1))[:3] == (0, 0, 0)
                assert view.getpixel((5, 1))[:3] == (255, 255, 255)
        assert "已删除" in file_operate("rm", result["view"], root=session)
    for box in ([0, 1, 641, 10], [2, 0, 2, 3], [0, 0, 640, 480]):
        assert "WARN" in evidence(session, image_path="attachments/source", scale=5, box=box)
    assert "WARN" in evidence(session, image_path="attachments/../attachments/source", scale=3)
    assert "SCRIPT_ARGUMENT_INVALID" in evidence(session, image_path="attachments/source", scale=100)
    assert path.read_bytes() == original and not list((session / "workspace").iterdir())


def test_bad_document_and_outside_media_are_not_followed(session):
    word = session / "workspace/guide/word"
    (word / "_rels").mkdir(parents=True)
    body = '<w:p><a:blip r:embed="other"/></w:p>'
    (word / "document.xml").write_text(DOCUMENT.format(body), encoding="utf-8")
    (word / "_rels/document.xml.rels").write_text(
        '<Relationships><Relationship Id="other" Target="media/%2e%2e%2Fother.png"/></Relationships>',
        encoding="utf-8",
    )
    result = json.loads(evidence(session, docx_dir="workspace/guide"))
    ref = result["paragraphs"][0]["items"][0]
    assert ref["warning"].startswith("WARN") and "image" not in ref
    (word / "document.xml").write_text("<!DOCTYPE doc><doc/>", encoding="utf-8")
    assert "WARN" in evidence(session, docx_dir="workspace/guide")
    assert "WARN" in evidence(session, docx_dir="../other")
