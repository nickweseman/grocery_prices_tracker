from typer.testing import CliRunner

from arbiter.cli import app
from tests.conftest import FIXTURES

runner = CliRunner()


def invoke(db_path, *args, **kw):
    return runner.invoke(app, [*args, "--db", str(db_path)], **kw)


def test_cli_import_list_export(db_path, tmp_path):
    r = invoke(db_path, "items", "import", str(FIXTURES / "items_5.csv"))
    assert r.exit_code == 0, r.output
    assert "Imported 5 new, 0 updated." in r.output
    r = invoke(db_path, "items", "list")
    assert r.exit_code == 0 and r.output.count("B00EXAMPL") == 5
    out = tmp_path / "out.csv"
    r = invoke(db_path, "items", "export", str(out))
    assert r.exit_code == 0 and len(out.read_text().splitlines()) == 6


def test_cli_crud(db_path):
    r = invoke(db_path, "items", "add", "--name", "Milk",
               "--amazon", "https://www.amazon.com/dp/B00EXAMPL2",
               "--walmart", "https://www.walmart.com/ip/Milk/10450114",
               "--amazon-size", "128", "--walmart-size", "128", "--unit", "fl_oz")
    assert r.exit_code == 0 and "Added item 1" in r.output, r.output
    assert invoke(db_path, "items", "edit", "1", "--qty", "2").exit_code == 0
    assert "default_qty      2" in invoke(db_path, "items", "show", "1").output
    assert invoke(db_path, "items", "deactivate", "1").exit_code == 0
    assert "No items." in invoke(db_path, "items", "list", "--active-only").output
    r = invoke(db_path, "items", "delete", "1", input="n\n")
    assert r.exit_code != 0
    assert invoke(db_path, "items", "delete", "1", "--yes").exit_code == 0
    assert invoke(db_path, "items", "show", "1").exit_code == 1


def test_cli_rejects_bad_input(db_path):
    r = invoke(db_path, "items", "add", "--name", "X", "--amazon", "nope", "--walmart", "1",
               "--amazon-size", "1", "--walmart-size", "1", "--unit", "oz")
    assert r.exit_code == 1
