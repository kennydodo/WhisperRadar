import ast
from pathlib import Path


def _missing_refs():
    """studio.py is huge and imports the whole app, so the helper is lifted out of its source."""
    src = (Path(__file__).resolve().parents[1] / "whisperradar" / "studio.py").read_text(encoding="utf-8")
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "missing_refs")
    ns: dict = {"Path": Path}
    exec(compile(ast.Module([node], []), "studio", "exec"), ns)
    return ns["missing_refs"]


def test_a_ref_counts_only_when_its_file_exists(tmp_path):
    f = _missing_refs()
    (tmp_path / "a.png").write_bytes(b"x")
    reg = {"CH_A": str(tmp_path / "a.png"), "BG_DEAD": str(tmp_path / "gone.png"), "BG_EMPTY": ""}
    assert f(["CH_A", "BG_DEAD", "BG_EMPTY", "OBJ_X"], reg) == ["BG_DEAD", "BG_EMPTY", "OBJ_X"]
    assert f([], reg) == [] and f(None, reg) == []
