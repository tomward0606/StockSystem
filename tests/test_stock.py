"""Behaviour tests for the Stock System (orders, dispatches, catalogue, sign-in)."""
import os
import re
import threading
import time

import pytest

import app as stock_app
from conftest import ENGINEER, SAMPLE_ROWS, csv_rows, rows_to_csv


def db_get(app, model, ident):
    with app.app_context():
        obj = stock_app.db.session.get(model, ident)
        if obj is not None:
            stock_app.db.session.expunge(obj)
        return obj


def count(app, model):
    with app.app_context():
        return model.query.count()


def page(response):
    return response.get_data(as_text=True)


# -- Home -----------------------------------------------------------------------

def test_home_shows_real_status(client, public_csv):
    html = page(client.get("/"))
    assert "Connected" in html
    assert "Not set up" in html        # no MAIL_PASSWORD
    assert "Read only" in html         # no GITHUB_TOKEN


def test_home_status_when_configured(client, app, github, monkeypatch):
    monkeypatch.setitem(app.config, "MAIL_PASSWORD", "x")
    html = page(client.get("/"))
    assert "Configured" in html
    assert "Ready" in html


# -- Outstanding orders list ---------------------------------------------------------

def test_orders_list_totals_ignore_nulls_and_over_sent_lines(client, make_order):
    make_order(ENGINEER, [
        ("A", "Part A", 2, None, False),   # NULL sent still counts as 2 outstanding
        ("B", "Part B", 4, 1, False),      # 3 outstanding
        ("C", "Part C", 1, 3, False),      # over-sent: must not reduce the total
    ])
    make_order("Tom.Ward@Servitech.co.uk", [("D", "Part D", 1, 0, False)])   # same person, other case
    make_order("dan.jones@servitech.co.uk", [("E", "Part E", 3, 3, False)])
    html = page(client.get("/admin/parts_orders_list"))

    assert html.count(">tom.ward@servitech.co.uk</a>") == 1
    tom_row = re.search(r"tom\.ward@servitech\.co\.uk</a></td>\s*<td[^>]*>(\d+)</td>", html)
    assert tom_row and tom_row.group(1) == "6"
    no_outstanding = html.split("No Outstanding Items", 1)[1]
    assert "dan.jones@servitech.co.uk" in no_outstanding
    assert "Home" in html


# -- Order detail and dispatching ---------------------------------------------------

def dispatch_form(item_ids, quantities, picker="Dan", sent_before=None, flags=None, **extra):
    form = {"picker_name": picker}
    for item_id, qty in zip(item_ids, quantities):
        form[f"send_{item_id}"] = str(qty)
        form[f"sent_before_{item_id}"] = str((sent_before or {}).get(item_id, 0))
        if (flags or {}).get(item_id):
            form[f"back_order_{item_id}"] = "on"
    form.update(extra)
    return form


def test_detail_matches_engineer_case_insensitively(client, make_order):
    make_order(ENGINEER, [("2SI/LA1/583", "Pressure reducer", 2, 0, False)])
    html = page(client.get("/admin/parts_order_detail/TOM.WARD@servitech.co.uk"))
    assert "2SI/LA1/583" in html
    assert 'name="sent_before_' in html


def test_dispatch_records_note_updates_order_and_emails(client, app, make_order, monkeypatch):
    monkeypatch.setitem(app.config, "MAIL_PASSWORD", "x")
    ids = make_order(ENGINEER, [
        ("2SI/AB1/160", 'Seal <O-ring> & "cap"', 4, 1, False),
        ("2KE/ABL/002", "Hose", 1, 0, False),
    ])
    with stock_app.mail.record_messages() as outbox:
        response = client.post(f"/admin/parts_order_detail/{ENGINEER}",
                               data=dispatch_form(ids, [2, 0], sent_before={ids[0]: 1}),
                               follow_redirects=True)
    html = page(response)
    assert "Dispatch recorded successfully. Picked by: Dan." in html
    assert f"emailed to {ENGINEER}" in html

    item = db_get(app, stock_app.PartsOrderItem, ids[0])
    assert item.quantity_sent == 3
    with app.app_context():
        note = stock_app.DispatchNote.query.one()
        assert note.picker_name == "Dan"
        assert [(i.part_number, i.quantity_sent) for i in note.items] == [("2SI/AB1/160", 2)]

    assert len(outbox) == 1
    assert outbox[0].recipients == [ENGINEER]
    assert "&lt;O-ring&gt; &amp; &#34;cap&#34;" in outbox[0].html
    assert "<O-ring>" not in outbox[0].html


def test_dispatch_without_email_settings_says_so(client, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 2, 0, False)])
    html = page(client.post(f"/admin/parts_order_detail/{ENGINEER}",
                            data=dispatch_form(ids, [1]), follow_redirects=True))
    assert "Email is not set up, so no dispatch note was emailed." in html


@pytest.mark.parametrize("bad", ["abc", "1.5", "-1"])
def test_dispatch_rejects_quantities_that_are_not_whole_numbers(client, app, make_order, bad):
    ids = make_order(ENGINEER, [("A", "Part A", 2, 0, False), ("B", "Part B", 2, 0, False)])
    response = client.post(f"/admin/parts_order_detail/{ENGINEER}", data=dispatch_form(ids, [bad, 1]))
    assert response.status_code == 400
    html = page(response)
    assert "Nothing was dispatched" in html
    assert "is not a whole number" in html
    assert count(app, stock_app.DispatchNote) == 0
    assert db_get(app, stock_app.PartsOrderItem, ids[1]).quantity_sent == 0


def test_dispatch_rejects_more_than_remaining(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 2, 0, False)])
    response = client.post(f"/admin/parts_order_detail/{ENGINEER}", data=dispatch_form(ids, [5]))
    assert response.status_code == 400
    assert "only 2 left to send, but 5 was entered" in page(response)
    assert count(app, stock_app.DispatchNote) == 0


def test_dispatch_from_a_stale_page_is_refused(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 4, 1, False)])
    # The page was opened when nothing had been sent yet.
    response = client.post(f"/admin/parts_order_detail/{ENGINEER}",
                           data=dispatch_form(ids, [2], sent_before={ids[0]: 0}))
    assert response.status_code == 400
    html = page(response)
    assert "dispatched by someone else" in html
    assert re.search(rf'name="send_{ids[0]}"[^>]*value="0"', html, re.S)
    assert count(app, stock_app.DispatchNote) == 0
    assert db_get(app, stock_app.PartsOrderItem, ids[0]).quantity_sent == 1


def test_dispatch_of_an_item_that_is_no_longer_outstanding_is_refused(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 2, 2, False), ("B", "Part B", 2, 0, False)])
    response = client.post(f"/admin/parts_order_detail/{ENGINEER}", data=dispatch_form(ids, [1, 1]))
    assert response.status_code == 400
    assert "A is no longer outstanding" in page(response)
    assert count(app, stock_app.DispatchNote) == 0


def test_dispatch_needs_a_picker_and_keeps_what_was_typed(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    response = client.post(f"/admin/parts_order_detail/{ENGINEER}", data=dispatch_form(ids, [2], picker=""))
    assert response.status_code == 400
    html = page(response)
    assert "Please select or enter a picker name." in html
    assert re.search(rf'name="send_{ids[0]}"[^>]*value="2"', html, re.S)
    assert count(app, stock_app.DispatchNote) == 0


def test_custom_picker_name_is_tidied(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    client.post(f"/admin/parts_order_detail/{ENGINEER}",
                data=dispatch_form(ids, [1], picker="other", custom_picker_name="  Sam   Smith "))
    with app.app_context():
        assert stock_app.DispatchNote.query.one().picker_name == "Sam Smith"


def test_back_order_flag_only_change(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    html = page(client.post(f"/admin/parts_order_detail/{ENGINEER}",
                            data=dispatch_form(ids, [0], flags={ids[0]: True}), follow_redirects=True))
    assert "Back order flags updated." in html
    assert db_get(app, stock_app.PartsOrderItem, ids[0]).back_order is True
    assert count(app, stock_app.DispatchNote) == 0


def test_flags_of_lines_not_on_the_page_are_left_alone(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    later = make_order(ENGINEER, [("B", "Part B", 1, 0, True)])   # arrived after the page was opened
    client.post(f"/admin/parts_order_detail/{ENGINEER}", data=dispatch_form(ids, [1]))
    assert db_get(app, stock_app.PartsOrderItem, later[0]).back_order is True


def test_no_changes_gives_a_warning(client, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    html = page(client.post(f"/admin/parts_order_detail/{ENGINEER}",
                            data=dispatch_form(ids, [0]), follow_redirects=True))
    assert "No items were dispatched and no changes were made." in html


def test_cancel_removes_line_and_empty_order(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    html = page(client.post(f"/admin/cancel_order_item/{ids[0]}", data={"email": ENGINEER}, follow_redirects=True))
    assert "Removed item A from the order." in html
    assert count(app, stock_app.PartsOrderItem) == 0
    assert count(app, stock_app.PartsOrder) == 0


def test_cancel_keeps_order_with_other_lines(client, app, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False), ("B", "Part B", 1, 0, False)])
    client.post(f"/admin/cancel_order_item/{ids[0]}", data={"email": ENGINEER})
    assert count(app, stock_app.PartsOrder) == 1
    assert count(app, stock_app.PartsOrderItem) == 1


def test_cancelling_twice_does_not_error(client, make_order):
    ids = make_order(ENGINEER, [("A", "Part A", 3, 0, False)])
    client.post(f"/admin/cancel_order_item/{ids[0]}", data={"email": ENGINEER})
    response = client.post(f"/admin/cancel_order_item/{ids[0]}", data={"email": ENGINEER}, follow_redirects=True)
    assert response.status_code == 200
    assert "already been removed" in page(response)



@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL", "").startswith("postgres"),
                    reason="row locking needs PostgreSQL (set TEST_DATABASE_URL)")
def test_two_people_dispatching_the_same_line_at_once(app, make_order, monkeypatch):
    ids = make_order(ENGINEER, [("A", "Part A", 2, 0, False)])
    real_lookup = stock_app.get_outstanding_items

    def slow_lookup(email, lock=False):
        items = real_lookup(email, lock=lock)
        if lock:
            time.sleep(0.5)   # hold the lines while the second request arrives
        return items

    monkeypatch.setattr(stock_app, "get_outstanding_items", slow_lookup)
    statuses = []

    def submit():
        with app.test_client() as other_client:
            response = other_client.post(f"/admin/parts_order_detail/{ENGINEER}", data=dispatch_form(ids, [2]))
            statuses.append(response.status_code)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
        time.sleep(0.1)
    for thread in threads:
        thread.join()

    assert sorted(statuses) == [302, 400]           # one recorded, one refused
    assert db_get(app, stock_app.PartsOrderItem, ids[0]).quantity_sent == 2
    assert count(app, stock_app.DispatchNote) == 1

def test_engineer_page_shows_latest_dispatches_only(client, make_dispatch):
    for day in range(30):
        make_dispatch(ENGINEER, [("A", "Part A", 1)], days_ago=day + 1)
    html = page(client.get(f"/admin/parts_order_detail/{ENGINEER}"))
    assert html.count('class="dispatch-card"') == stock_app.DETAIL_HISTORY_LIMIT
    assert "Showing the latest 25 of 30 dispatches." in html


# -- Dispatch history and notes --------------------------------------------------------

def test_dispatch_history_paginates_and_filters(client, make_dispatch):
    for day in range(60):
        make_dispatch(ENGINEER, [("A", "Part A", 1)], days_ago=day + 1)
    for day in range(5):
        make_dispatch("dan.jones@servitech.co.uk", [("B", "Part B", 2)], days_ago=day + 1)

    first = page(client.get("/admin/dispatched_orders"))
    assert first.count('class="dispatch-card"') == 50
    assert "Page 1 of 2" in first
    assert "65 dispatches" in first
    assert "styles.css" not in first and "style.css" in first

    second = page(client.get("/admin/dispatched_orders?page=2"))
    assert second.count('class="dispatch-card"') == 15

    clamped = page(client.get("/admin/dispatched_orders?page=99"))
    assert "Page 2 of 2" in clamped

    dan = page(client.get("/admin/dispatched_orders?engineer=DAN.JONES@servitech.co.uk"))
    assert dan.count('class="dispatch-card"') == 5
    assert "Dispatches for dan.jones@servitech.co.uk" in dan


def test_dispatch_note_lists_back_orders(client, make_order, make_dispatch):
    make_order(ENGINEER, [("BO1", "Back ordered part", 3, 1, True)])
    note_id = make_dispatch(ENGINEER, [("A", "Part A", 1)])
    html = page(client.get(f"/admin/dispatch_note/{note_id}"))
    assert "BO1" in html
    assert "No items currently on back order." not in html
    assert "Generated" in html and "UTC" in html
    assert "window.print()" in html                         # the Print button
    assert "addEventListener('load'" not in html            # but no automatic print


def test_dispatch_note_without_back_orders(client, make_dispatch):
    note_id = make_dispatch(ENGINEER, [("A", "Part A", 1)])
    html = page(client.get(f"/admin/dispatch_note/{note_id}?print=1"))
    assert "No items currently on back order." in html
    assert "addEventListener('load'" in html


def test_dispatch_note_404(client):
    assert client.get("/admin/dispatch_note/12345").status_code == 404


def test_email_html_is_escaped(app, make_order, make_dispatch):
    make_order(ENGINEER, [("BO<1>", "Back <b>ordered</b>", 3, 1, True)])
    note_id = make_dispatch("<script>x</script>@servitech.co.uk", [("A&B", "<img src=x>", 1)], picker="<i>Dan</i>")
    with app.app_context():
        note = stock_app.db.session.get(stock_app.DispatchNote, note_id)
        html = stock_app.build_html_email(note.items, stock_app.get_back_orders(ENGINEER), note)
    assert "<img src=x>" not in html and "&lt;img src=x&gt;" in html
    assert "<script>" not in html
    assert "<i>Dan</i>" not in html
    assert "Back &lt;b&gt;ordered&lt;/b&gt;" in html


# -- Catalogue: viewing --------------------------------------------------------------

def test_catalogue_is_read_only_without_a_token(client, public_csv):
    html = page(client.get("/admin/catalogue"))
    assert "Editing is switched off" in html
    assert 'class="editable-cell"' not in html
    assert "Add New Part" not in html
    assert "2KE/HAC/012" in html


def test_catalogue_reads_the_fresh_copy_when_a_token_is_set(client, github):
    rows = [list(r) for r in SAMPLE_ROWS]
    rows[1][1] = "Fresh description"
    github.content = rows_to_csv(rows)            # API copy has the latest edit
    html = page(client.get("/admin/catalogue"))   # raw copy is still the old one
    assert "Fresh description" in html
    assert "Glass Mixing Coils" not in html


def test_catalogue_marks_duplicate_codes(client, github):
    html = page(client.get("/admin/catalogue"))
    assert html.count('data-product-code="2KE/GXE/000" data-occurrence="0"') == 1
    assert html.count('data-product-code="2KE/GXE/000" data-occurrence="1"') == 1
    assert re.search(r'id="partsCount"[^>]*>\s*7 parts\s*<', html)


def test_catalogue_category_filter_is_exact(client, github):
    html = page(client.get("/admin/catalogue?category=Sampler"))
    assert "2KE/GXE/000" in html
    assert "2SI/AB1/160" not in html          # category "Samplers"
    assert "Showing 2 of 7 parts" in html


def test_catalogue_search(client, github):
    html = page(client.get("/admin/catalogue?search=watersam"))
    assert "Showing 1 of 7 parts" in html


# -- Catalogue: editing ----------------------------------------------------------------

def put_field(client, code, field, value, original, occurrence=0, url_code=None):
    return client.put(f"/admin/catalogue/part/{url_code or code}", json={
        "product_code": code, "occurrence": occurrence,
        "field": field, "value": value, "original": original,
    })


def test_edit_keeps_quotes_and_only_changes_one_line(client, github):
    before = github.content
    value = '12" pipe \'A\' <b>bold</b>, with comma'
    response = put_field(client, "2SI/AB1/160", "description", value,
                         'Side Sample Pot Elbow Fitting 3/8" BSP x10mm Aztec 600')
    assert response.status_code == 200
    assert response.get_json()["success"] is True
    assert response.get_json()["value"] == value

    message, after = github.commits[-1]
    assert message == "Update part: 2SI/AB1/160"
    assert "\r\n" in after and after.count("\n") == after.count("\r\n")
    changed = [(a, b) for a, b in zip(before.split("\r\n"), after.split("\r\n")) if a != b]
    assert len(changed) == 1
    row = next(r for r in csv_rows(after) if r[0] == "2SI/AB1/160")
    assert row[1] == value


def test_saving_an_unchanged_value_makes_no_commit(client, github):
    response = put_field(client, "01-SER-SGMC", "make", "  Parts ", "Parts")
    assert response.status_code == 200
    assert response.get_json()["message"] == "No changes to save."
    assert github.commits == []


def test_edit_is_refused_when_someone_else_changed_the_field(client, github):
    response = put_field(client, "01-SER-SGMC", "description", "New", "An older description")
    assert response.status_code == 409
    assert "changed by someone else" in response.get_json()["message"]
    assert github.commits == []


def test_edit_of_the_second_copy_of_a_duplicate_code(client, github):
    response = put_field(client, "2KE/GXE/000", "description", "Watersam chamber",
                         "Sample Chamber - (for use with WS312E)", occurrence=1)
    assert response.status_code == 200
    rows = [r for r in csv_rows(github.content) if r[0] == "2KE/GXE/000"]
    assert rows[0][1] == "Sample Chamber - (for use with WS312E)" and rows[0][3] == "Genie"
    assert rows[1][1] == "Watersam chamber" and rows[1][3] == "Watersam"


def test_edit_is_reapplied_when_github_reports_a_conflict(client, github):
    rows = [list(r) for r in SAMPLE_ROWS]
    rows[1][3] = "Changed by a colleague"
    github.before_next_put = lambda fake: fake.external_commit(rows_to_csv(rows))

    response = put_field(client, "2KE/HAC/012", "make", "Hach Lange", "")
    assert response.status_code == 200
    final = {r[0]: r for r in csv_rows(github.content)}
    assert final["01-SER-SGMC"][3] == "Changed by a colleague"      # their change kept
    assert final["2KE/HAC/012"][3] == "Hach Lange"                  # ours applied on top
    assert [m for m, _ in github.commits] == ["Someone else's change", "Update part: 2KE/HAC/012"]


def test_edit_gives_up_after_repeated_conflicts(client, github):
    github.put_statuses = [409, 409, 409]
    response = put_field(client, "2KE/HAC/012", "make", "Hach Lange", "")
    assert response.status_code == 409
    assert "at the same time" in response.get_json()["message"]
    assert github.commits == []


def test_github_error_is_reported(client, github):
    github.put_statuses = [422]
    response = put_field(client, "2KE/HAC/012", "make", "Hach Lange", "")
    assert response.status_code == 502
    assert response.get_json()["success"] is False
    assert "error 422" in response.get_json()["message"]


def test_edit_validation(client, github):
    assert put_field(client, "NOPE", "make", "x", "").status_code == 404
    assert put_field(client, "01-SER-SGMC", "product_code", "x", "").status_code == 400
    assert put_field(client, "01-SER-SGMC", "make", "x" * 300, "Parts").status_code == 400
    assert github.commits == []


def test_older_page_payload_still_works(client, github):
    response = client.put("/admin/catalogue/part/2KE%2FHAC%2F012", json={"make": "Hach"})
    assert response.status_code == 200
    assert next(r for r in csv_rows(github.content) if r[0] == "2KE/HAC/012")[3] == "Hach"


def test_codes_are_not_decoded_twice(client, github):
    # The browser sends ABC%41 as ABC%2541; it must not become "ABCA".
    response = client.put("/admin/catalogue/part/ABC%2541", json={"make": "Percent"})
    assert response.status_code == 200
    assert next(r for r in csv_rows(github.content) if r[0] == "ABC%41")[3] == "Percent"


def test_edit_and_delete_a_value_with_a_tab_in_it(client, github):
    # A real description (2SI/AB1/295) has a tab in it, and the page sends it back as it is.
    tab_row = ["TAB/001", "CALIBRATION STD\tCOAGS", "Reagents", "", "", ""]
    github.external_commit(github.content + rows_to_csv([tab_row]))
    response = put_field(client, "TAB/001", "description", "CALIBRATION STD COAGS", "CALIBRATION STD\tCOAGS")
    assert response.status_code == 200, response.get_json()
    assert next(r for r in csv_rows(github.content) if r[0] == "TAB/001")[1] == "CALIBRATION STD COAGS"

    github.external_commit(github.content + rows_to_csv([["TAB/002"] + tab_row[1:]]))
    response = client.delete("/admin/catalogue/part/TAB/002", json={
        "product_code": "TAB/002", "occurrence": 0, "description": "CALIBRATION STD\tCOAGS"})
    assert response.status_code == 200, response.get_json()
    assert not any(r[0] == "TAB/002" for r in csv_rows(github.content))


def test_delete_the_second_copy_of_a_duplicate_code(client, github):
    response = client.delete("/admin/catalogue/part/2KE%2FGXE%2F000", json={
        "product_code": "2KE/GXE/000", "occurrence": 1,
        "description": "Sample Chamber - (for use with WS312E)"})
    assert response.status_code == 200
    rows = [r for r in csv_rows(github.content) if r[0] == "2KE/GXE/000"]
    assert len(rows) == 1 and rows[0][3] == "Genie"
    assert github.commits[-1][0] == "Delete part: 2KE/GXE/000"


def test_delete_is_refused_when_the_row_changed(client, github):
    response = client.delete("/admin/catalogue/part/01-SER-SGMC", json={
        "product_code": "01-SER-SGMC", "occurrence": 0, "description": "Something else"})
    assert response.status_code == 409
    assert github.commits == []


def test_editing_without_a_token_is_refused(client, public_csv):
    response = client.put("/admin/catalogue/part/01-SER-SGMC",
                          json={"field": "make", "value": "x", "original": "Parts"})
    assert response.status_code == 503
    assert "GITHUB_TOKEN" in response.get_json()["message"]


def test_add_part_sorts_and_commits(client, github):
    response = client.post("/admin/catalogue/part", data={
        "product_code": " 2KE/ABC/001 ", "description": "New\npart", "category": "Samplers"},
        follow_redirects=True)
    assert "Successfully added part: 2KE/ABC/001" in page(response)
    rows = csv_rows(github.content)
    codes = [r[0] for r in rows[1:]]
    assert codes == sorted(codes)
    added = next(r for r in rows if r[0] == "2KE/ABC/001")
    assert added[1] == "New part"
    assert github.commits[-1][0] == "Add new part: 2KE/ABC/001"


def test_add_part_refuses_duplicates_and_keeps_the_form(client, github):
    response = client.post("/admin/catalogue/part", data={
        "product_code": "2ke/hac/012", "description": "My typed description"})
    assert response.status_code == 409
    html = page(response)
    assert "Part 2KE/HAC/012 already exists." in html
    assert 'value="My typed description"' in html
    assert github.commits == []


def test_add_part_needs_a_code(client, github):
    response = client.post("/admin/catalogue/part", data={"product_code": "  "})
    assert response.status_code == 400
    assert "Product code is required." in page(response)


def test_flash_messages_are_shown_as_text(client, github):
    github.put_statuses = [422]
    response = client.post("/admin/catalogue/part", data={"product_code": "ZZ'<script>alert(1)</script>"})
    html = page(response)
    # The message (which repeats the typed code) is an escaped alert, never script.
    assert "Could not add part ZZ&#39;&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)" not in html


def test_nothing_is_written_when_the_file_cannot_be_read(client, github):
    github.content = "foo,bar\r\n1,2\r\n"
    response = client.post("/admin/catalogue/part", data={"product_code": "NEW-1"})
    assert "no &#39;Product Code&#39; column" in page(response)
    assert github.commits == []


def test_nothing_is_written_when_rows_would_be_lost(client, github):
    rows = [list(r) for r in SAMPLE_ROWS] + [[f"P{i}", "d", "c", "m", "x", ""] for i in range(20)]
    text = rows_to_csv(rows).replace("Glass Mixing Coils", '"Glass Mixing Coils', 1)
    github.content = text
    response = client.post("/admin/catalogue/part", data={"product_code": "NEW-1"})
    assert "could not be read cleanly" in page(response)
    assert github.commits == []


def test_export_has_a_bom_and_uses_the_fresh_copy(client, github):
    github.content = github.content.replace("Glass Mixing Coils", "Fresh coils")
    response = client.get("/admin/catalogue/export")
    assert response.mimetype == "text/csv"
    body = response.get_data()
    assert body.startswith(b"\xef\xbb\xbf")
    assert b"Fresh coils" in body
    assert "×".encode("utf-8") in body


def test_parser_handles_bom_and_cp1252():
    parts = stock_app.parse_csv_content("﻿Product Code,Description\r\nA1,Thing\r\n")
    assert parts[0]["product_code"] == "A1"
    assert stock_app.decode_csv_bytes("caf\xe9".encode("cp1252")) == "café"


def with_colour_columns():
    """SAMPLE_ROWS plus the Colour and Installs columns the ordering portal reads."""
    colours = ["Green", "Yellow", "Red", "Purple", "Green", "", "Red"]
    rows = [SAMPLE_ROWS[0] + ["Colour", "Installs"]]
    for row, colour in zip(SAMPLE_ROWS[1:], colours):
        rows.append(row + [colour, "Yes" if colour == "Red" else ""])
    return rows_to_csv(rows)


def test_saving_keeps_columns_the_stock_system_does_not_show(client, github):
    # Writing back only six columns wiped Colour and Installs on 27 Feb and 20 Apr 2026.
    github.external_commit(with_colour_columns())
    before = github.content

    response = put_field(client, "01-SER-SGMC", "make", "Parts Ltd", "Parts")
    assert response.status_code == 200
    changed = [(a, b) for a, b in zip(before.split("\r\n"), github.content.split("\r\n")) if a != b]
    assert changed == [(
        "01-SER-SGMC,Glass Mixing Coils,Phoenix,Parts,Cambridge Glassblowing,01-SER-SGMC.png,Green,",
        "01-SER-SGMC,Glass Mixing Coils,Phoenix,Parts Ltd,Cambridge Glassblowing,01-SER-SGMC.png,Green,",
    )]

    response = put_field(client, "2KE/GXE/000", "make", "Watersam UK", "Watersam", occurrence=1)
    assert response.status_code == 200
    assert [r[3:] for r in csv_rows(github.content) if r[0] == "2KE/GXE/000"] == [
        ["Genie", "GX Environmental", "", "Yellow", ""],
        ["Watersam UK", "GX Environmental", "", "Red", "Yes"],
    ]

    client.post("/admin/catalogue/part", data={"product_code": "2KE/ABC/001", "description": "New part"})
    rows = csv_rows(github.content)
    assert rows[0] == SAMPLE_ROWS[0] + ["Colour", "Installs"]
    assert next(r for r in rows if r[0] == "2KE/ABC/001")[6:] == ["", ""]

    response = client.delete("/admin/catalogue/part/TEST PART 2", json={
        "product_code": "TEST PART 2", "occurrence": 0, "description": "Test, with comma"})
    assert response.status_code == 200
    rows = csv_rows(github.content)
    expected = [(r[0], r[6], r[7]) for r in csv_rows(before)[1:] if r[0] != "TEST PART 2"]
    assert [(r[0], r[6], r[7]) for r in rows[1:] if r[0] != "2KE/ABC/001"] == expected
    assert all(len(r) == 8 for r in rows)


def test_a_file_with_a_repeated_column_is_not_rewritten(client, github):
    rows = [SAMPLE_ROWS[0] + ["Colour", "Colour"]] + [row + ["Green", "Red"] for row in SAMPLE_ROWS[1:]]
    github.external_commit(rows_to_csv(rows))
    response = put_field(client, "01-SER-SGMC", "make", "Parts Ltd", "Parts")
    assert response.status_code == 500
    assert "more than one column called 'Colour'" in response.get_json()["message"]
    assert len(github.commits) == 1          # only the file set up above


def test_catalogue_round_trip_keeps_every_column_in_order():
    text = rows_to_csv([
        ["Product Code", "Colour", "Description", "Category", "Make", "Manufacturer", "image", "Installs", "Notes"],
        ["A1", "Green", "Thing, with comma", "Cat", "", "", "a1.png", "Yes", 'Said "hi"'],
        ["B2", "", "Other", "", "", "", "", "", ""],
    ])
    columns, parts = stock_app.parse_catalogue(text, strict=True)
    assert stock_app.serialise_catalogue(parts, columns) == text


def test_debug_routes_are_gone(client):
    assert client.get("/admin/catalogue/debug_test").status_code == 404
    assert client.get("/admin/catalogue/test_edit").status_code == 404


# -- Optional sign-in -----------------------------------------------------------------

def test_sign_in_is_off_by_default(client):
    assert client.get("/admin/parts_orders_list").status_code == 200
    assert client.get("/login").status_code == 302


def test_sign_in_flow(client, monkeypatch):
    monkeypatch.setattr(stock_app, "STOCK_ADMIN_PASSWORD", "secret")

    response = client.get("/admin/parts_orders_list?x=1")
    assert response.status_code == 302
    assert "/login?next=" in response.headers["Location"]

    api = client.put("/admin/catalogue/part/A", json={"make": "x"})
    assert api.status_code == 401 and api.get_json()["success"] is False

    wrong = client.post("/login", data={"password": "nope", "next": "/admin/parts_orders_list"})
    assert wrong.status_code == 401
    assert "Incorrect password" in page(wrong)

    right = client.post("/login", data={"password": "secret", "next": "/admin/parts_orders_list"})
    assert right.status_code == 302 and right.headers["Location"].endswith("/admin/parts_orders_list")
    assert client.get("/admin/parts_orders_list").status_code == 200
    assert "Sign out" in page(client.get("/"))

    client.get("/logout")
    assert client.get("/admin/parts_orders_list").status_code == 302


@pytest.mark.parametrize("target", ["//evil.example", "https://evil.example/", "/\\evil.example"])
def test_sign_in_never_redirects_off_site(client, monkeypatch, target):
    monkeypatch.setattr(stock_app, "STOCK_ADMIN_PASSWORD", "secret")
    response = client.post("/login", data={"password": "secret", "next": target})
    assert response.status_code == 302
    assert response.headers["Location"] in ("/", "http://localhost/")
