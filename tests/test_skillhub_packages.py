from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

import pytest


REPO = Path(__file__).resolve().parents[1]
BUILTINS = REPO / "umeko" / "builtin_skills"
spec = importlib.util.spec_from_file_location("skillhub_packaging", REPO / "scripts/package_skillhub_skills.py")
packager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packager)


@pytest.fixture
def packages(tmp_path):
    source = tmp_path / "source"
    shutil.copytree(BUILTINS, source, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for pack in ("drawio-flowchart", "drawio-design-principle"):
        config = source / pack / "assets/config.json"
        data = json.loads(config.read_text(encoding="utf-8"))
        data["drawio_path"] = "C:/fixture-only/private/drawio.exe"
        data["render_urls"] = ["https://renderer.example.test/render"]
        config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    entry = source / "drawio-flowchart/SKILL.md"
    entry.write_text(entry.read_text(encoding="utf-8") + "\n管理员自定义正文必须完整保留。\n", encoding="utf-8")
    snapshot = tmp_path / "snapshot"
    packager.export_skills(source, snapshot, "1.0.0")
    output = tmp_path / "release"
    archives = packager.package_skills(snapshot, output)
    return source, snapshot, output, archives


def run(pack, root, script, arguments):
    (root / "workspace").mkdir(parents=True, exist_ok=True)
    args_file = root / "workspace/arguments.json"
    args_file.write_text(json.dumps(arguments, ensure_ascii=False), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(pack / "scripts/run.py"), script, "--root", str(root), "--args-file", str(args_file)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    return completed.returncode, json.loads(completed.stdout)


def test_complete_portable_reproducible_packages(packages, tmp_path):
    source, snapshot, output, archives = packages
    assert {p.stem for p in archives} == {"doc-image-qc", "drawio-flowchart", "image-reasoning", "drawio-correction", "document-check", "hyperlink-check", "drawio-design-principle"}
    for archive_path in archives:
        with zipfile.ZipFile(archive_path) as archive:
            assert archive.testzip() is None
            entry = archive.read("SKILL.md").decode("utf-8")
            fields = packager.validate_entry(entry)
            assert fields["slug"] == f"umeiko-{archive_path.stem}"
            original = source / archive_path.stem / "SKILL.md"
            assert packager.entry_parts(original.read_bytes().decode("utf-8"))[1].strip() in entry
            manifest = json.loads(archive.read("package-manifest.json"))
            assert manifest["source_files_sha256"][original.relative_to(source).as_posix()] == packager.digest(original.read_bytes())
            for relative, data in packager.safe_files(source / archive_path.stem).items():
                if relative == "SKILL.md":
                    continue
                if relative == "assets/config.json" and archive_path.stem in {"drawio-flowchart", "drawio-design-principle"}:
                    assert json.loads(archive.read(relative)) == {**json.loads(data), "drawio_path": "", "render_urls": []}
                else:
                    assert archive.read(relative) == data
            if archive_path.stem == "drawio-flowchart":
                assert {"references/linux-deployment.md", "assets/Dockerfile.linux.txt",
                        "scripts/drawio_headless.sh", "scripts/linux_smoke.py"} <= set(archive.namelist())
                assert not any(b"mermaid" in archive.read(member).lower() for member in archive.namelist())
            if archive_path.stem == "drawio-correction":
                assert json.loads(archive.read("assets/config.json"))["render_urls"] == []
    assert json.loads((source / "drawio-flowchart/assets/config.json").read_text(encoding="utf-8"))["drawio_path"]
    second = packager.package_skills(snapshot, tmp_path / "repeat")
    assert [p.read_bytes() for p in archives] == [p.read_bytes() for p in second]
    checksums = (output / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert all(packager.digest(path.read_bytes()) in checksums for path in archives)


def test_checked_in_qc_releases_match_builtins_and_agent_definition(tmp_path):
    archives = {p.stem: p for p in packager.package_skills(REPO / "skillhub", tmp_path)}
    with zipfile.ZipFile(archives["doc-image-qc"]) as full, zipfile.ZipFile(archives["doc-image-qc-lite"]) as lite:
        profile = json.loads(lite.read("agent-definition.json"))
        assert profile["skill_names"] == ["doc-image-qc-lite.md"]
        assert profile["version"] == packager.validate_entry(lite.read("SKILL.md").decode())["version"]
        assert lite.read("scripts/screenshot_evidence.py") == (
            REPO / "skillhub/doc-image-qc-lite/scripts/screenshot_evidence.py"
        ).read_bytes()
        for archive in (full, lite):
            fields = packager.validate_entry(archive.read("SKILL.md").decode())
            manifest = json.loads(archive.read("package-manifest.json"))
            assert fields["version"] == manifest["version"]
        source = BUILTINS / "doc-image-qc"
        original = (source / "SKILL.md").read_text(encoding="utf-8")
        assert packager.entry_parts(original)[1].strip() in full.read("SKILL.md").decode()
        checks = (source / "references/checks.md").read_text(encoding="utf-8")
        assert full.read("references/checks.md").decode() == checks
        assert full.read("scripts/render_report.py") == (source / "scripts/render_report.py").read_bytes()


def test_packaged_runner_prepares_and_generates_both_diagram_types(packages, tmp_path):
    _, _, _, archives = packages
    pack = tmp_path / "unpacked"
    with zipfile.ZipFile(next(p for p in archives if p.stem == "drawio-flowchart")) as archive:
        archive.extractall(pack)
    root = tmp_path / "任务目录"
    (root / "attachments").mkdir(parents=True)
    (root / "attachments/需求.md").write_text("业务需求只在文件内读取", encoding="utf-8")
    code, prepared = run(pack, root, "prepare_drawio.py", {"document_paths": ["attachments/需求.md"], "diagram_type": "auto"})
    assert code == 0 and prepared["ok"]
    assert all((root / p).is_file() for p in prepared["files"])
    assert "architecture" in (root / prepared["files"][0]).read_text(encoding="utf-8")
    for kind in ("flowchart", "architecture"):
        rule = (pack / "references" / f"{kind}.md").read_text(encoding="utf-8")
        xml = re.search(r"```xml\n(.*?)```", rule, re.S).group(1)
        (root / "generate/source.xml").write_text(xml, encoding="utf-8")
        code, result = run(pack, root, "generate_drawio.py", {"source_path": "generate/source.xml", "diagram_type": kind,
                                                            "output_name": kind, "formats": []})
        assert code == 0 and result["ok"]
        assert result["diagram_type"] == kind and not result["visual_review_performed"]
        xml = ET.parse(root / result["files"][0])
        assert any(c.get("vertex") == "1" for c in xml.iter("mxCell"))
    code, failed = run(pack, root, "generate_drawio.py", {"source_path": "generate/不存在.xml", "formats": []})
    assert code != 0 and not failed["ok"] and failed["files"] == []
    config = pack / "assets/config.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["drawio_path"] = str(tmp_path / "missing-renderer")
    config.write_text(json.dumps(data), encoding="utf-8")
    code, failed = run(pack, root, "generate_drawio.py", {"source_path": "generate/source.xml", "formats": ["png"]})
    assert code == 1 and not failed["ok"] and failed["status"] == "partial" and failed["exit_code"] == 1
    assert failed["files"] == ["generate/flowchart.drawio"] and (root / failed["files"][0]).is_file()
    assert failed["errors"][0]["code"] == "renderer_unavailable" and "图片导出未完成" in failed["result"]


def test_correction_package_runs_without_the_original_package(packages, tmp_path):
    source, _, _, archives = packages
    pack = tmp_path / "correction-pack"
    with zipfile.ZipFile(next(p for p in archives if p.stem == "drawio-correction")) as archive:
        archive.extractall(pack)
    assert not (pack / "drawio-flowchart").exists()
    assert (pack / "references/style.md").read_bytes() == (source / "drawio-flowchart/references/style.md").read_bytes()
    manifest = json.loads((pack / "package-manifest.json").read_text(encoding="utf-8"))
    assert "drawio-flowchart/references/style.md" in manifest["source_files_sha256"]
    assert json.loads((pack / "assets/config.json").read_text(encoding="utf-8"))["drawio_path"] == ""
    root = tmp_path / "correction-task"
    code, prepared = run(pack, root, "prepare_correction.py", {"source_text": "flowchart TD\nA --> B"})
    assert code == 0 and prepared["ok"]
    xml = re.search(r"```xml\n(.*?)```", (source / "drawio-flowchart/references/flowchart.md").read_text(encoding="utf-8"), re.S).group(1)
    (root / prepared["source_path"]).write_text(xml, encoding="utf-8")
    code, result = run(pack, root, "finish_correction.py", {"manifest_path": prepared["manifest_path"]})
    assert code == 0 and result["ok"] and (root / result["files"][0]).is_file()
    code, result = run(pack, root, "prepare_correction.py", {"source_text": "做图片质检"})
    assert code != 0 and result["status"] == "rejected" and result["files"] == []


def test_portable_runner_retains_stderr_in_failure_json(tmp_path):
    pack = tmp_path / "package"
    (pack / "scripts").mkdir(parents=True)
    (pack / "drawio-flowchart").mkdir()
    shutil.copy2(REPO / "scripts/skillhub/run.py", pack / "scripts/run.py")
    (pack / "scripts/generate_drawio.py").write_text(
        'import sys\nprint("ImportError: fixture dependency missing",file=sys.stderr)\nsys.exit(7)', encoding="utf-8")
    code, failed = run(pack, tmp_path / "task", "generate_drawio.py", {})
    assert code == 1 and not failed["ok"] and failed["exit_code"] == 7
    assert "fixture dependency missing" in failed["result"] and "fixture dependency missing" in failed["stderr"]


def test_packaged_report_contains_inspected_image(packages, tmp_path):
    import base64

    _, _, _, archives = packages
    pack = tmp_path / "report-pack"
    with zipfile.ZipFile(next(p for p in archives if p.stem == "doc-image-qc")) as archive:
        archive.extractall(pack)
    root = tmp_path / "report-task"
    (root / "attachments").mkdir(parents=True)
    (root / "generate").mkdir()
    (root / "attachments/sample.png").write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="))
    report = {"document": "image-inspection", "items": [{"image": "attachments/sample.png", "status": "PASS",
               "checks": [{"id": "C1", "name": "图文一致", "status": "NA", "note": "没有正文参照"}]}]}
    (root / "generate/qc-report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    code, result = run(pack, root, "render_report.py", {"data_path": "generate/qc-report.json", "doc_dir": ""})
    assert code == 0 and result["ok"]
    assert all((root / relative).is_file() for relative in result["files"])
    with zipfile.ZipFile(root / next(p for p in result["files"] if p.endswith(".zip"))) as archive:
        assert archive.testzip() is None
        assert "attachments/sample.png" in archive.namelist()
        assert any(p.endswith(".html") for p in archive.namelist())


def test_manifest_detects_unreviewed_modification(packages, tmp_path):
    _, snapshot, _, _ = packages
    entry = snapshot / "image-reasoning/SKILL.md"
    entry.write_text(entry.read_text(encoding="utf-8") + "\n未经审核的编辑。\n", encoding="utf-8")
    with pytest.raises(ValueError, match="快照清单不匹配"):
        packager.package_skills(snapshot, tmp_path / "invalid")


def test_rejects_binary_members_and_keeps_existing_snapshot(packages, tmp_path):
    source, snapshot, _, _ = packages
    with pytest.raises(ValueError, match="目标已经存在"):
        packager.export_skills(source, snapshot, "1.0.1")
    (source / "drawio-flowchart/assets/tool.exe").write_bytes(b"MZ\0")
    with pytest.raises(ValueError, match="不支持的文件类型"):
        packager.export_skills(source, tmp_path / "invalid-export", "1.0.0")
