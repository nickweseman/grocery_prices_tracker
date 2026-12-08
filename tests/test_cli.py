from typer.testing import CliRunner

from arbiter.cli import app
from tests.conftest import FIXTURES

runner = CliRunner()


def invoke(db_path, *args, **kw):
    return runner.invoke(app, [*args, "--db", str(db_path)], **kw)


def test_cli_import_list_export(db_path, tmp_path):
    r = invoke(db_path, "items", "import", str(FIXTURES / "items_5.csv"))
    assert r.exit_code == 0, r.output
    assert "Imported 5 new, 0 updated item(s); 11 listing(s) added, 0 updated." in r.output
    r = invoke(db_path, "items", "list")
    assert r.exit_code == 0 and r.output.count("B00EXAMPL") == 5
    out = tmp_path / "out.csv"
    r = invoke(db_path, "items", "export", str(out))
    assert r.exit_code == 0 and len(out.read_text().splitlines()) == 12


def test_cli_crud(db_path):
    r = invoke(db_path, "items", "add", "--name", "Milk",
               "--amazon", "https://www.amazon.com/dp/B00EXAMPL2",
               "--walmart", "https://www.walmart.com/ip/Milk/10450114",
               "--amazon-size", "128", "--walmart-size", "128", "--unit", "fl_oz")
    assert r.exit_code == 0 and "Added item 1" in r.output, r.output
    assert invoke(db_path, "items", "edit", "1", "--suggest-larger", "30%").exit_code == 0
    assert "suggest_larger_threshold   0.3" in invoke(db_path, "items", "show", "1").output
    r = invoke(db_path, "items", "option-add", "1", "--store", "walmart", "--listing", "10450115", "--size", "64")
    assert r.exit_code == 0 and "Added option 3 to item 1" in r.output, r.output
    assert invoke(db_path, "items", "option-edit", "1", "--qty", "2").exit_code == 0
    out = invoke(db_path, "items", "show", "1").output
    assert "option    1  amazon    B00EXAMPL2  size   128 x2  preferred" in out
    assert "option    3  walmart     10450115  size       64  other" in out
    r = invoke(db_path, "items", "option-add", "1", "--store", "walmart", "--listing", "10450115", "--size", "64")
    assert r.exit_code == 1 and "already used" in r.output
    assert invoke(db_path, "items", "option-remove", "3", "--yes").exit_code == 0
    assert "10450115" not in invoke(db_path, "items", "show", "1").output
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


def test_cli_add_one_store_only(db_path):
    r = invoke(db_path, "items", "add", "--name", "Sweet potato", "--walmart", "44390964", "--walmart-size", "17.27",
               "--unit", "oz")
    assert r.exit_code == 0, r.output
    out = invoke(db_path, "items", "list").output
    assert "44390964" in out and "Sweet potato" in out
    r = invoke(db_path, "items", "add", "--name", "X", "--walmart", "1", "--unit", "oz")
    assert r.exit_code == 1 and "--walmart-size is required" in r.output


def test_cli_carts_dry_run(db_path, tmp_path, settings):
    from arbiter.carts import plan_from_form, run_items, save_plan
    from arbiter.db import open_session
    from arbiter.evaluate import evaluate_runs
    from tests.conftest import D, add_pair, opt
    from tests.test_evaluate import make_run, obs

    r = invoke(db_path, "carts", "--run", "1", "--data-dir", str(tmp_path))
    assert r.exit_code == 1 and "no run with id 1" in r.output
    with open_session(db_path) as s:
        bread = add_pair(s, name="Bread", amazon_asin="B00EXAMPL2", walmart_item_id="222", amazon_size=D(20),
                         walmart_size=D(20))
        run = make_run(s)
        obs(s, run, bread, "amazon", "4.00")
        obs(s, run, bread, "walmart", "3.00")
        evaluate_runs(s, settings)
        r = invoke(db_path, "carts", "--run", str(run.id), "--data-dir", str(tmp_path))
        assert r.exit_code == 1 and "no saved plan" in r.output
        lines, _ = plan_from_form(run_items(s, run, settings), {bread.id}, {bread.id: str(opt(bread, "walmart").id)},
                                  {bread.id: "2"}, {})
        save_plan(s, run.id, lines)
    for args in (["--dry-run"], []):  # the default adds nothing either (decided 2026-12-08)
        r = invoke(db_path, "carts", "--run", "1", *args, "--data-dir", str(tmp_path))
        assert r.exit_code == 0, r.output
        assert "URL: https://www.walmart.com/sc/cart/addToCart?items=222_2" in r.output
        assert "Nothing was added" in r.output and "Opening Edge" not in r.output
    assert (tmp_path / "logs" / "run-1.jsonl").exists()
