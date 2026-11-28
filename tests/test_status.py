"""``status`` against states built for real: imports, syncs against the simulator,
and the failures they record. It only reads the database."""

from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from catalog_sync.cli import app
from catalog_sync.db.base import Base
from catalog_sync.exit_codes import ExitCode
from catalog_sync.importer import import_feed
from catalog_sync.status import ProductStatus, Verdict, collect_status, format_status
from conftest import REPO_ROOT
from test_sync import Env, Wrap, account_of, env, seed, small_portal

pytestmark = pytest.mark.integration
__all__ = ["env"]  # the fixture, shared with test_sync


def status(env: Env, product_id: str) -> tuple[ProductStatus, str]:
    found = collect_status(env.engine, product_id, max_title_length=80)
    return found, "\n".join(format_status(found))


def verdicts(found: ProductStatus) -> dict[int, Verdict]:
    return {view.account_id: view.verdict for view in found.accounts}


def test_published_product_is_in_sync(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Faro delantero,12.50,1|3")
    env.sync()

    found, text = status(env, "K1")

    assert found.known and verdicts(found) == {1: Verdict.IN_SYNC, 3: Verdict.IN_SYNC}
    assert "Catálogo: activa" in text
    assert "Cuenta 1: AL DÍA · anuncio L1 «Faro delantero» 12.50" in text
    assert "Último cambio: publicada en la sincronización #1" in text
    assert "importación #1 · alta: «Faro delantero» 12.50, cuentas 1, 3" in text


def test_status_reads_only_the_database(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")
    env.sync()
    calls = len(env.sim.calls())
    rows = {table.name: env.count(table) for table in Base.metadata.sorted_tables}

    status(env, "K1")
    status(env, "NOPE")

    assert len(env.sim.calls()) == calls
    assert {table.name: env.count(table) for table in Base.metadata.sorted_tables} == rows


def test_quarantined_product_keeps_its_data_and_says_why(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")
    env.sync()
    env.import_csv("K1,Pieza,GRATIS,1")  # forced: 100% invalid

    found, text = status(env, "K1")

    assert found.quarantined
    assert verdicts(found) == {1: Verdict.IN_SYNC}  # still published with the good data
    assert "Catálogo: activa, EN CUARENTENA" in text
    assert "el feed actual (importación #2) trae filas inválidas" in text
    assert "se mantienen los datos válidos de la importación #1" in text
    assert "línea 2: price 'GRATIS' no es un número con punto decimal" in text


def test_quarantine_ends_when_the_feed_brings_valid_rows_again(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")
    env.import_csv("K1,Pieza,GRATIS,1")  # quarantined in import 2
    env.import_csv("K1,Pieza,11.00,1")  # valid again in import 3

    found, text = status(env, "K1")

    assert not found.quarantined
    assert "CUARENTENA" not in text and "línea" not in text
    assert found.product is not None and str(found.product.price) == "11.00"


def test_new_product_with_invalid_rows_was_never_created(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1", "NEW,Pieza nueva,abc,1")

    found, text = status(env, "NEW")

    assert found.known and found.product is None
    assert "Catálogo: NO ESTÁ en el catálogo." in text
    assert "son inválidas, así que no se ha dado de alta" in text
    assert "línea 3: price 'abc' no es un número con punto decimal" in text


def test_unavailable_account_is_the_reason(env: Env) -> None:
    env.sim.reset(failures={})  # boot accounts: 4 is expired
    env.import_csv("K1,Pieza,10.00,1|4")
    env.sync()

    found, text = status(env, "K1")

    assert verdicts(found) == {1: Verdict.IN_SYNC, 4: Verdict.MISSING}
    assert "Cuenta 4: PENDIENTE DE PUBLICAR" in text
    assert "Esta cuenta aún no se ha leído de Piezalia." in text
    assert "la cuenta no está disponible (token_expired) desde" in text


def test_blocked_removal_points_to_allow_mass_delete(env: Env) -> None:
    small_portal(env, [seed(1, f"ORPH{i:02}") for i in range(12)])
    env.import_csv("K1,Pieza,10.00,1")
    env.sync()

    found, text = status(env, "ORPH03")

    assert found.known and found.product is None
    assert verdicts(found) == {1: Verdict.TO_REMOVE}
    assert "Cuenta 1: PENDIENTE DE RETIRAR · anuncio L4" in text
    assert "la retirada está bloqueada por el límite de retiradas" in text
    assert "sync --allow-mass-delete" in text


def test_catalog_change_waiting_for_the_next_sync(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1", "K2,Pieza,10.00,1")
    env.sync()
    env.import_csv("K1,Pieza,12.00,1", "K2,Pieza,10.00,1")

    found, text = status(env, "K1")

    assert verdicts(found) == {1: Verdict.OUTDATED}
    assert "Diferencia: precio 10.00 en Piezalia, 12.00 en catálogo" in text
    assert "el catálogo cambió en la importación #2, después de la última sincronización" in text
    assert "importación #2 · cambio: precio 10.00 → 12.00" in text


def test_removed_and_restored_history(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1", "K2,Pieza,10.00,1")
    env.import_csv("K2,Pieza,10.00,1")  # K1 leaves the feed
    removed, removed_text = status(env, "K1")
    env.import_csv("K1,Pieza nueva,11.00,1|2", "K2,Pieza,10.00,1")  # and comes back

    found, text = status(env, "K1")

    assert "Catálogo: RETIRADA del catálogo" in removed_text
    assert "Retirada porque el feed de la importación #2" in removed_text
    assert [e.kind.value for e in found.events] == ["restored", "removed", "created"]
    assert (
        "importación #3 · vuelve al catálogo: precio 10.00 → 11.00; "
        "título «Pieza» → «Pieza nueva»; cuentas 1 → 1, 2"
    ) in text
    assert "todavía no se ha ejecutado ninguna sincronización" in text
    assert removed.product is not None and not removed.product.active


def test_orphan_listing_removed_by_sync(env: Env) -> None:
    small_portal(env, [seed(2, "OLD", "Vieja", "3.00")])
    env.import_csv("K1,Pieza,10.00,1")
    env.sync()

    found, text = status(env, "OLD")

    assert found.known and verdicts(found) == {2: Verdict.REMOVED}
    assert "No está en el catálogo, así que no debe publicarse." in text
    assert "Último cambio: retirada en la sincronización #1" in text


def test_failed_duplicate_removal_is_pending(env: Env) -> None:
    small_portal(env, [seed(1, "K1"), seed(1, "K1")])
    env.import_csv("K1,Pieza,10.00,1")

    def deletes_fail(request: httpx.Request) -> httpx.Response | None:
        if request.method == "DELETE" and account_of(request) == 1:
            return httpx.Response(503, json={"error": "unavailable", "detail": "down"})
        return None

    env.sync(Wrap(deletes_fail))

    found, text = status(env, "K1")

    [view] = found.accounts
    assert view.verdict is Verdict.IN_SYNC and not view.settled
    assert "Duplicados de este sku pendientes de retirar: L2" in text
    assert "la última operación (retirar (sincronización #1" in text
    assert "falló: unavailable. Se reintentará." in text


def test_uncertain_write_is_explained(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")

    def post_never_answers(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST":
            raise httpx.ReadTimeout("lost", request=request)  # not applied, and...
        if request.method == "GET" and env.sim.calls(1).count(("GET", None, 200)) >= 1:
            return httpx.Response(503, json={"error": "unavailable", "detail": "down"})
        return None  # ...the check cannot read the account

    env.sync(Wrap(post_never_answers))

    found, text = status(env, "K1")

    assert verdicts(found) == {1: Verdict.MISSING}
    assert "no se sabe si la última operación (publicar" in text
    assert "La próxima sincronización lo comprobará" in text


def test_a_later_rejected_feed_is_flagged(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")
    import_feed(
        env.factory,
        b"",
        file_name="vacio.csv",
        known_accounts=(1,),
        max_invalid_ratio=0.1,
        max_removed_ratio=0.2,
    )

    _, text = status(env, "K1")

    assert "Aviso: el último feed (importación #2" in text
    assert "fue rechazado (no_rows); el catálogo sigue siendo la de la importación #1" in text


def test_long_titles_show_what_is_published(env: Env) -> None:
    small_portal(env)
    title = "Piloto trasero " + "muy " * 30 + "largo"
    env.import_csv(f"K1,{title},10.00,1")
    env.sync()

    found, text = status(env, "K1")

    assert verdicts(found) == {1: Verdict.IN_SYNC}
    assert "En Piezalia se publica recortado a 80 caracteres" in text


def test_unknown_product_suggests_ids_differing_in_case(env: Env) -> None:
    small_portal(env)
    env.import_csv("pca0432,Pieza,10.00,1")

    found, text = status(env, "PCA0432")

    assert not found.known
    assert found.suggestions == ("pca0432",)
    assert text == (
        "No hay ninguna pieza con product_id 'PCA0432'.\n"
        "¿Quizá: pca0432? (se distinguen mayúsculas)"
    )


def test_real_feeds_recovered_post_and_expired_account(env: Env) -> None:
    env.import_bytes((REPO_ROOT / "data" / "feed_dia1.csv").read_bytes())
    env.sync()  # boot portal: account 4 expired; 5110541 is lost and recovered

    found, text = status(env, "5110541")

    assert verdicts(found) == {1: Verdict.IN_SYNC, 2: Verdict.IN_SYNC, 4: Verdict.MISSING}
    assert "se comprobó que el anuncio sí se había creado" in text
    assert "token_expired" in text


# --------------------------------------------------------------------------------- CLI


def test_cli_status(env: Env, empty_database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_SYNC_DATABASE_URL", empty_database_url)
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")
    runner = CliRunner()

    known = runner.invoke(app, ["status", "  K1 "])  # surrounding spaces are ignored
    unknown = runner.invoke(app, ["status", "K9"])

    assert known.exit_code == ExitCode.OK, known.output
    assert known.output.startswith("Pieza K1\nCatálogo: activa\n")
    assert unknown.exit_code == ExitCode.FAILURE
    assert "No hay ninguna pieza con product_id 'K9'." in unknown.output


def test_cli_status_without_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "CATALOG_SYNC_DATABASE_URL", "postgresql+psycopg://x:y@127.0.0.1:1/none_test"
    )

    result = CliRunner().invoke(app, ["status", "K1"])

    assert result.exit_code == ExitCode.FAILURE
    assert "No se puede consultar la base de datos" in result.output
