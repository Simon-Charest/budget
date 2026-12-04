from __future__ import annotations

import hashlib
import importlib
import sqlite3
import sys
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook


def load_budget_app():
    app_path = Path(__file__).resolve().parents[1] / "__main__.py"
    spec = importlib.util.spec_from_file_location("budget_application", app_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_amount_import_accepts_workbook_number_formats():
    budget_app = load_budget_app()
    assert budget_app._parse_amount("263,50", 1) == 263.5
    assert budget_app._parse_amount("1 010.30", 2) == 1010.3
    assert budget_app._parse_amount("1.010,30", 3) == 1010.3


def test_runtime_configuration_uses_environment_and_project_relative_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDGET_DATABASE", "instance/budget.sqlite3")
    monkeypatch.setenv("BUDGET_DATABASE_PASSWORD", "test-database-password")
    monkeypatch.setenv("BUDGET_WORKBOOK", "data/source.xlsx")
    monkeypatch.setenv("BUDGET_HOST", "0.0.0.0")
    monkeypatch.setenv("BUDGET_PORT", "8765")
    monkeypatch.setenv("BUDGET_COOKIE_SECURE", "yes")
    monkeypatch.setenv("BUDGET_SESSION_HOURS", "6")
    monkeypatch.setenv("BUDGET_PROXY_HEADERS", "off")
    monkeypatch.setenv("BUDGET_FORWARDED_ALLOW_IPS", "10.0.0.2")
    monkeypatch.setenv("BUDGET_LOG_LEVEL", "DEBUG")
    budget_app = load_budget_app()

    assert budget_app.DATABASE_FILE == budget_app.ROOT / "instance" / "budget.sqlite3"
    assert budget_app.DATABASE_PASSWORD == "test-database-password"
    assert budget_app.WORKBOOK_FILE == budget_app.ROOT / "data" / "source.xlsx"
    assert budget_app.HOST == "0.0.0.0"
    assert budget_app.PORT == 8765
    assert budget_app.COOKIE_SECURE is True
    assert budget_app.SESSION_HOURS == 6
    assert budget_app.PROXY_HEADERS is False
    assert budget_app.FORWARDED_ALLOW_IPS == "10.0.0.2"
    assert budget_app.LOG_LEVEL == "DEBUG"


def make_workbook(path: Path, market_amount: float = 12.5) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Brut"
    sheet.append(["Date", "Montant", "Type", "Fournisseur", "Description", "Payé par", "À transférer à", "Commentaires"])
    sheet.append([date(2025, 1, 3), market_amount, "food", "Market", "Groceries 2025-01-03 00:00:00", "Sam", None, None])
    sheet.append([date(2025, 1, 4), 7.25, "books", "Cafe", None, "Alex", "Sam", "Morning 2025-01-04 00:00:00"])
    workbook.save(path)


def create_test_app(monkeypatch, tmp_path):
    workbook_path = tmp_path / "budget.xlsx"
    database_path = tmp_path / "budget.sqlite3"
    make_workbook(workbook_path)
    monkeypatch.setenv("BUDGET_DATABASE", str(database_path))
    monkeypatch.setenv("BUDGET_DATABASE_PASSWORD", "test-database-password")
    monkeypatch.setenv("BUDGET_WORKBOOK", str(workbook_path))
    budget_app = load_budget_app()
    budget_app.initialize_database()
    return budget_app, TestClient(budget_app.app)


def test_workbook_imports_budget_sheet_and_refreshes_when_changed(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 2
        assert [tuple(row) for row in db.execute(
            "SELECT spent_on, amount, transfer_to, description FROM expenses ORDER BY id"
        ).fetchall()] == [
            ("2025-01-03", 12.5, None, "Groceries 2025-01-03"),
            ("2025-01-04", 7.25, "Sam", "Morning 2025-01-04"),
        ]
        assert "comments" not in {
            row["name"] for row in db.execute("PRAGMA table_info(expenses)")
        }
        db.execute("UPDATE expenses SET amount = 999")
    make_workbook(budget_app.WORKBOOK_FILE, market_amount=13.5)
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert db.execute("SELECT SUM(amount) FROM expenses").fetchone()[0] == 20.75
    client.close()


def test_legacy_comments_are_merged_into_description_and_column_removed(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("ALTER TABLE expenses ADD COLUMN comments TEXT")
        db.execute(
            "UPDATE expenses SET description = 'Groceries; organic', comments = 'Weekly shop' WHERE id = 1"
        )
        db.execute("UPDATE expenses SET description = NULL, comments = 'No prior description' WHERE id = 2")

    budget_app.initialize_database()

    with budget_app.connect() as db:
        rows = db.execute("SELECT description FROM expenses ORDER BY id").fetchall()
        assert [row["description"] for row in rows] == [
            "Groceries; organic; Weekly shop",
            "No prior description",
        ]
        assert "comments" not in {
            row["name"] for row in db.execute("PRAGMA table_info(expenses)")
        }
    client.close()


def test_plaintext_database_is_migrated_to_encrypted_sqlcipher(monkeypatch, tmp_path):
    database_path = tmp_path / "budget.sqlite3"
    legacy = sqlite3.connect(database_path)
    legacy.execute("CREATE TABLE expenses (id INTEGER PRIMARY KEY, amount REAL NOT NULL)")
    legacy.executemany("INSERT INTO expenses (amount) VALUES (?)", [(12.5,), (7.25,)])
    legacy.commit()
    legacy.close()
    monkeypatch.setenv("BUDGET_DATABASE", str(database_path))
    monkeypatch.setenv("BUDGET_DATABASE_PASSWORD", "secure-test-database-password")
    budget_app = load_budget_app()

    with budget_app.connect() as db:
        assert tuple(db.execute("SELECT COUNT(*), SUM(amount) FROM expenses").fetchone()) == (2, 19.75)
    assert database_path.read_bytes()[:16] != b"SQLite format 3\x00"
    assert list(tmp_path.glob("*.plaintext")) == []
    backup_path = tmp_path / "verified-backup.sqlite3"
    assert budget_app.backup_database(backup_path) == 2
    assert budget_app.verify_database(backup_path) == 2

    monkeypatch.setenv("BUDGET_DATABASE_PASSWORD", "a different incorrect password")
    wrong_key_app = load_budget_app()
    try:
        with wrong_key_app.connect():
            pass
    except ValueError as exc:
        assert "verify BUDGET_DATABASE_PASSWORD" in str(exc)
    else:
        raise AssertionError("A wrong SQLCipher password must not open the database.")


def test_imported_budget_remains_available_after_workbook_is_removed(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.WORKBOOK_FILE.unlink()
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 2
    client.close()


def test_budget_apis_are_private_and_login_filters_expenses(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    home = client.get("/")
    assert home.status_code == 200
    assert '<span class="brand-mark">B</span><span>Budget</span>' in home.text
    assert '<span class="footer-right" data-i18n="copyright"></span>' in home.text
    assert 'class="brand-dot"' not in home.text
    assert "login-form" in home.text
    login_panel = home.text[home.text.index('<div class="login-panel">'):home.text.index("</section>", home.text.index('<div class="login-panel">'))]
    assert 'data-i18n="privateSpace"' not in login_panel
    assert 'data-i18n="welcome"' not in login_panel
    assert 'data-i18n="signInPrompt"' not in login_panel
    assert 'data-i18n="privateNote"' not in login_panel
    assert "YOUR MONEY, IN FOCUS" not in home.text
    assert "art-caption" not in home.text
    translations = client.get("/static/app.js").text
    assert "VOTRE ESPACE PRIVÉ" not in translations
    assert "Voyez vos finances autrement." not in translations
    assert "Connectez-vous pour consulter le budget du foyer." not in translations
    assert "Votre budget est privé et réservé aux utilisateurs connectés." not in translations
    nav = home.text[home.text.index('<nav id="navigation"'):home.text.index("</nav>")]
    assert [nav.index(f'data-view="{view}"') for view in ("budget", "users", "categories", "report")] == sorted(
        nav.index(f'data-view="{view}"') for view in ("budget", "users", "categories", "report")
    )
    assert 'id="budget-month-filter" data-month-filter' in home.text
    assert 'data-search-field="filter_date"' not in home.text
    assert '<select id="budget-category-filter" data-search-field="filter_category">' in home.text
    assert '<input aria-label="Filter category" data-search-field="filter_category">' not in home.text
    assert 'id="clear-filters-button"' in home.text
    budget_table = home.text[home.text.index('<table><thead><tr>'):home.text.index("</table>", home.text.index('<table><thead><tr>'))]
    assert all(f'data-budget-sort="{field}"' in budget_table for field in (
        "spent_on", "supplier", "category", "amount", "paid_by", "transfer_to", "description"
    ))
    assert 'data-i18n="comments"' not in home.text
    form = home.text[home.text.index('id="expense-form"'):home.text.index("</form>", home.text.index('id="expense-form"'))]
    fields = ['for="expense-date"', 'for="expense-supplier"', 'for="expense-category"',
              'for="expense-amount"', 'for="expense-payer"', 'for="expense-recipient"',
              'for="expense-description"']
    assert [form.index(field) for field in fields] == sorted(form.index(field) for field in fields)
    assert home.text.index('id="budget-view"') < home.text.index('id="budget-error"') < home.text.index('id="expense-rows"')
    assert 'data-i18n="footerNote"' not in home.text
    assert 'id="categories-link"' in home.text
    assert 'id="categories-view"' in home.text
    assert 'id="categories-page-error"' in home.text
    assert home.text.index('id="categories-page-error"') < home.text.index('id="category-table-body"')
    assert 'id="add-category-button"' in home.text
    assert 'id="category-table-body"' in home.text
    assert 'id="category-existing"' not in home.text
    assert 'id="category-dialog"' in home.text
    assert 'id="category-en"' in home.text
    assert 'id="category-fr"' in home.text
    category_table = home.text[home.text.index('class="category-table"'):home.text.index("</table>", home.text.index('class="category-table"'))]
    assert 'data-i18n="categoryEnglish"' in category_table
    assert 'data-i18n="categoryFrench"' in category_table
    assert 'id="category-filter-en"' in category_table
    assert 'id="category-filter-fr"' in category_table
    assert 'data-category-sort="name_en"' in category_table
    assert 'data-category-sort="name_fr"' in category_table
    category_view = home.text[home.text.index('id="categories-view"'):home.text.index('id="report-view"')]
    assert 'data-i18n="categorySettings"' not in category_view
    assert 'data-i18n="categoriesSubtitle"' not in category_view
    assert "Please check the information you entered." not in home.text
    assert 'id="add-user-button"' in home.text
    assert 'id="users-table-body"' in home.text
    assert 'data-i18n="name"' in home.text
    assert 'data-i18n="accountType"' in home.text
    assert 'id="user-dialog"' in home.text
    assert 'id="user-form"' in home.text
    assert 'id="user-admin"' in home.text
    assert '<select id="expense-payer" name="paid_by">' in home.text
    assert '<select id="expense-recipient" name="transfer_to">' in home.text
    assert 'id="household-members-table-body"' not in home.text
    assert 'id="add-household-member-button"' not in home.text
    assert 'id="person-name"' in home.text
    assert 'id="user-email"' in home.text
    assert 'data-i18n="noAccount"' in home.text
    app_js = client.get("/static/app.js").text
    assert 'person.kind === "member" ? 2 : person.is_admin ? 0 : 1' in app_js
    assert 'a.name.localeCompare(b.name, language, { sensitivity: "base" })' in app_js
    assert home.headers["cache-control"] == "no-store"
    assert 'href="#report"' in home.text
    report_start = home.text.index('id="report-view"')
    users_start = home.text.index('id="users-view"')
    assert report_start < home.text.index('id="total-spent"') < users_start
    assert report_start < home.text.index('id="category-chart"') < users_start
    assert report_start < home.text.index('id="monthly-chart"') < users_start
    assert home.text.index('id="expense-rows"') < report_start
    assert home.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in home.headers["content-security-policy"]
    assert client.get("/favicon.svg").status_code == 200
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me").headers["cache-control"] == "no-store"
    assert client.get("/api/filters").status_code == 401
    assert client.get("/api/expenses").status_code == 401
    assert client.get("/api/users").status_code == 401
    assert client.get("/api/household-members").status_code == 401

    budget_app.create_user("admin@example.ca", "correct horse battery", "Sam", "Admin", is_admin=True)
    login = client.post(
        "/api/login",
        json={"email": "ADMIN@example.ca", "password": "correct horse battery"},
        headers={"Origin": "http://testserver"},
    )
    assert login.status_code == 200
    assert "httponly" in login.headers["set-cookie"].lower()
    assert "samesite=strict" in login.headers["set-cookie"].lower()
    assert client.get("/api/filters").json()["years"] == ["2025"]
    assert [member["name"] for member in client.get("/api/household-members").json()] == [
        "Alex", "Sam", "Sam Admin",
    ]

    expenses = client.get("/api/expenses", params={"category": "food"}).json()
    assert expenses["count"] == 1
    assert expenses["total"] == 12.5
    assert expenses["items"][0]["supplier"] == "Market"
    assert client.post("/api/logout", headers={"Origin": "http://testserver"}).status_code == 200
    assert client.get("/api/expenses").status_code == 401
    client.close()


def test_user_management_is_admin_only_and_password_is_never_stored(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("member@example.ca", "a sufficiently long password", "Alex", "Member")
    client.post(
        "/api/login",
        json={"email": "member@example.ca", "password": "a sufficiently long password"},
        headers={"Origin": "http://testserver"},
    )
    assert client.get("/api/users").status_code == 403
    assert client.post(
        "/api/users",
        json={
            "email": "new@example.ca",
            "password": "another sufficiently long password",
            "first_name": "New",
            "last_name": "User",
        },
        headers={"Origin": "http://testserver"},
    ).status_code == 403
    assert client.post(
        "/api/household-members",
        json={"name": "No access"},
        headers={"Origin": "http://testserver"},
    ).status_code == 403
    with budget_app.connect() as db:
        user = db.execute("SELECT password_salt, password_hash FROM users").fetchone()
        assert b"a sufficiently long password" not in user["password_salt"]
        assert user["password_hash"] != hashlib.sha256(b"a sufficiently long password").digest()
    client.close()


def test_cross_origin_login_is_rejected(monkeypatch, tmp_path):
    _, client = create_test_app(monkeypatch, tmp_path)
    response = client.post(
        "/api/login",
        json={"email": "admin@example.ca", "password": "password123456"},
        headers={"Origin": "https://attacker.example"},
    )
    assert response.status_code == 403
    client.close()


def test_admin_can_create_and_remove_user_accounts(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("admin@example.ca", "correct horse battery", "Sam", "Admin", is_admin=True)
    client.post(
        "/api/login",
        json={"email": "admin@example.ca", "password": "correct horse battery"},
        headers={"Origin": "http://testserver"},
    )
    headers = {"Origin": "http://testserver"}
    account = {
        "email": "new@example.ca",
        "password": "another sufficiently long password",
        "first_name": "New",
        "last_name": "User",
    }
    created = client.post("/api/users", json=account, headers=headers)
    assert created.status_code == 201
    assert len(client.get("/api/users").json()) == 2
    member_names = {member["name"] for member in client.get("/api/household-members").json()}
    assert "New User" in member_names
    account_id = created.json()["id"]
    updated = client.put(
        f"/api/users/{account_id}",
        json={
            "email": "updated@example.ca",
            "first_name": "Updated",
            "last_name": "Account",
            "is_admin": True,
            "password": None,
        },
        headers=headers,
    )
    assert updated.status_code == 200
    updated_account = next(user for user in client.get("/api/users").json() if user["id"] == account_id)
    assert (updated_account["email"], updated_account["first_name"], updated_account["is_admin"]) == (
        "updated@example.ca", "Updated", True
    )
    member_names = {member["name"] for member in client.get("/api/household-members").json()}
    assert "Updated Account" in member_names
    assert "New User" not in member_names
    assert client.put(
        f"/api/users/{account_id}",
        json={
            "email": "updated@example.ca",
            "first_name": "Updated",
            "last_name": "Account",
            "is_admin": False,
            "password": None,
        },
        headers=headers,
    ).status_code == 200
    own_id = next(user["id"] for user in client.get("/api/users").json() if user["email"] == "admin@example.ca")
    assert client.put(
        f"/api/users/{own_id}",
        json={
            "email": "admin@example.ca",
            "first_name": "Sam",
            "last_name": "Admin",
            "is_admin": False,
            "password": None,
        },
        headers=headers,
    ).status_code == 400
    assert client.delete(f"/api/users/{created.json()['id']}", headers=headers).status_code == 200
    member_names = {member["name"] for member in client.get("/api/household-members").json()}
    assert "Updated Account" in member_names
    assert client.delete(f"/api/users/{own_id}", headers=headers).status_code == 400
    client.close()


def test_expense_month_filters_sorting_and_crud(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("admin@example.ca", "correct horse battery", "Sam", "Admin", is_admin=True)
    headers = {"Origin": "http://testserver"}
    assert client.post(
        "/api/login",
        json={"email": "admin@example.ca", "password": "correct horse battery"},
        headers=headers,
    ).status_code == 200

    filters = client.get("/api/filters").json()
    assert filters["months"] == ["2025-01"]
    assert filters["payers"] == ["Alex", "Sam"]
    assert filters["recipients"] == ["Sam"]
    assert [member["name"] for member in client.get("/api/household-members").json()] == [
        "Alex", "Sam", "Sam Admin",
    ]
    default_month = client.get("/api/expenses").json()
    assert default_month["count"] == 2
    assert [item["spent_on"] for item in default_month["items"]] == ["2025-01-03", "2025-01-04"]
    assert [item["spent_on"] for item in client.get(
        "/api/expenses", params={"month": "all", "sort_by": "spent_on", "sort_dir": "desc"}
    ).json()["items"]] == ["2025-01-04", "2025-01-03"]
    assert [item["amount"] for item in client.get(
        "/api/expenses", params={"month": "all", "sort_by": "amount", "sort_dir": "desc"}
    ).json()["items"]] == [12.5, 7.25]
    assert [item["supplier"] for item in client.get(
        "/api/expenses", params={"month": "all", "sort_by": "supplier", "sort_dir": "asc"}
    ).json()["items"]] == ["Cafe", "Market"]
    assert client.get("/api/expenses", params={"sort_by": "unknown"}).status_code == 422
    assert client.get("/api/expenses", params={"month": "all", "filter_paid_by": "Alex"}).json()["count"] == 1
    assert client.get("/api/expenses", params={"month": "all", "filter_transfer_to": "Sam"}).json()["count"] == 1
    assert client.get("/api/expenses", params={"filter_date": "2025-01-03"}).json()["count"] == 1
    assert client.get("/api/expenses", params={"filter_amount": "12.50"}).json()["count"] == 1

    household_member = client.post(
        "/api/household-members", json={"name": "Taylor"}, headers=headers
    )
    assert household_member.status_code == 201
    household_member_data = household_member.json()
    assert household_member_data["name"] == "Taylor"
    assert set(household_member_data) == {"id", "name"}
    duplicate_member = client.post(
        "/api/household-members", json={"name": "Taylor Lee"}, headers=headers
    )
    assert duplicate_member.status_code == 201

    created_category = client.post(
        "/api/categories",
        json={"name_en": "Utilities", "name_fr": "Services publics"},
        headers=headers,
    )
    assert created_category.status_code == 201
    category_key = created_category.json()["category_key"]
    updated_category = client.put(
        "/api/categories/food",
        json={"name_en": "Food", "name_fr": "Alimentation"},
        headers=headers,
    )
    assert updated_category.status_code == 200
    assert any(item["category_key"] == category_key for item in client.get("/api/categories").json())
    assert client.get("/api/expenses", params={"filter_category": "Alimentation"}).json()["count"] == 1

    expense = {
        "spent_on": "2025-01-01",
        "amount": 42.75,
        "category": category_key,
        "supplier": "Power",
        "description": "Electricity 2025-01-01 00:00:00",
        "paid_by": "Taylor",
        "transfer_to": "Sam",
    }
    created = client.post("/api/expenses", json=expense, headers=headers)
    assert created.status_code == 201
    invalid_member_expense = {**expense, "paid_by": "Unknown person"}
    assert client.post("/api/expenses", json=invalid_member_expense, headers=headers).status_code == 422
    with budget_app.connect() as db:
        assert db.execute(
            "SELECT description FROM expenses WHERE id = ?", (created.json()["id"],)
        ).fetchone()["description"] == "Electricity 2025-01-01"
    duplicate_category = client.post(
        "/api/categories",
        json={"name_en": "Temporary duplicate", "name_fr": "Temporaire"},
        headers=headers,
    )
    assert duplicate_category.status_code == 201
    duplicate_expense = {**expense, "category": duplicate_category.json()["category_key"]}
    duplicate_expense_response = client.post(
          "/api/expenses", json=duplicate_expense, headers=headers
    )
    assert duplicate_expense_response.status_code == 201
    duplicate_expense_id = duplicate_expense_response.json()["id"]
    merged_category = client.put(
        f"/api/categories/{duplicate_category.json()['category_key']}",
        json={"name_en": " food ", "name_fr": "ALIMENTATION"},
        headers=headers,
    )
    assert merged_category.status_code == 200
    assert merged_category.json() == {
        "category_key": "food", "name_en": "Food", "name_fr": "Alimentation", "merged": True,
    }
    with budget_app.connect() as db:
        assert db.execute(
            "SELECT category FROM expenses WHERE id = ?", (duplicate_expense_id,)
        ).fetchone()["category"] == "food"
        assert db.execute(
            "SELECT COUNT(*) FROM categories WHERE category_key = ?",
            (duplicate_category.json()["category_key"],),
        ).fetchone()[0] == 0
    assert client.delete(
        f"/api/categories/{category_key}", headers=headers
    ).status_code == 409
    removable_category = client.post(
        "/api/categories",
        json={"name_en": "Other", "name_fr": "Autre"},
        headers=headers,
    )
    assert removable_category.status_code == 201
    assert client.delete(
        f"/api/categories/{removable_category.json()['category_key']}", headers=headers
    ).status_code == 200
    expense_id = created.json()["id"]
    all_month = client.get("/api/expenses", params={"month": "all"}).json()
    assert all_month["items"][0]["id"] == expense_id
    assert all_month["items"][0]["spent_on"] == "2025-01-01"

    expense["amount"] = 50
    expense["spent_on"] = "2025-02-01"
    assert client.put(f"/api/expenses/{expense_id}", json=expense, headers=headers).status_code == 200
    with budget_app.connect() as db:
        assert db.execute(
            "SELECT description FROM expenses WHERE id = ?", (expense_id,)
        ).fetchone()["description"] == "Electricity 2025-01-01"
    assert client.get("/api/filters").json()["months"] == ["2025-01", "2025-02"]
    assert client.get("/api/expenses", params={"month": "2025-02"}).json()["total"] == 50
    updated_member = client.put(
        f"/api/household-members/{household_member.json()['id']}",
        json={"name": "Taylor Lee"},
        headers=headers,
    )
    assert updated_member.status_code == 200
    assert updated_member.json() == {
        "id": duplicate_member.json()["id"], "name": "Taylor Lee", "merged": True,
    }
    with budget_app.connect() as db:
        assert db.execute(
            "SELECT paid_by FROM expenses WHERE id = ?", (expense_id,)
        ).fetchone()["paid_by"] == "Taylor Lee"
    assert client.delete(
        f"/api/household-members/{duplicate_member.json()['id']}", headers=headers
    ).status_code == 409
    assert client.delete(
        f"/api/household-members/{household_member.json()['id']}", headers=headers
    ).status_code == 404
    assert client.delete(
        f"/api/expenses/{duplicate_expense_id}", headers=headers
    ).status_code == 204
    assert client.delete(f"/api/expenses/{expense_id}", headers=headers).status_code == 204
    assert client.delete(f"/api/expenses/{expense_id}", headers=headers).status_code == 404
    assert client.delete(
        f"/api/household-members/{duplicate_member.json()['id']}", headers=headers
    ).status_code == 200
    client.close()


def test_dog_and_cat_expenses_are_merged_into_pet_once(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        # A database from before the migration: Dog and Cat in use, no Pet category
        db.execute("DELETE FROM app_metadata WHERE key LIKE 'migration:%'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [("dog", "Dog", "Chien"), ("cat", "Cat", "Chat")],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [("2025-02-01", 40.0, "dog"), ("2025-02-02", 15.0, "cat"), ("2025-02-03", 3.0, "Dog")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        categories = {row["category_key"]: tuple(row)[1:] for row in db.execute("SELECT * FROM categories")}
        assert "dog" not in categories and "cat" not in categories
        assert categories["pet"] == ("Pet", "Animal de compagnie")
        assert db.execute("SELECT COUNT(*), SUM(amount) FROM expenses WHERE category = 'pet'").fetchone()[:] == (3, 58.0)
        assert db.execute("SELECT COUNT(*) FROM expenses WHERE category IN ('food', 'books')").fetchone()[0] == 2
        # Applied once: a Dog category created later is kept
        db.execute("INSERT INTO categories (category_key, name_en, name_fr) VALUES ('dog', 'Dog', 'Chien')")
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert db.execute("SELECT 1 FROM categories WHERE category_key = 'dog'").fetchone()
    client.close()


def test_im_recipient_is_removed_from_expenses_and_members(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-23-remove-im-recipient'")
        db.execute("INSERT INTO household_members (name) VALUES ('Î.-M.')")
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, paid_by, transfer_to) VALUES (?, ?, ?, ?)",
            [("2025-03-01", 10.0, "Sam", "Î.-M."), ("2025-03-02", 20.0, "Alex", "Î.-M."), ("2025-03-03", 5.0, "Sam", "Alex")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM expenses WHERE transfer_to = 'Î.-M.'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM expenses WHERE spent_on LIKE '2025-03-%' AND transfer_to IS NULL").fetchone()[0] == 2
        assert db.execute("SELECT transfer_to FROM expenses WHERE spent_on = '2025-03-03'").fetchone()[0] == "Alex"
        assert db.execute("SELECT COUNT(*) FROM expenses WHERE spent_on LIKE '2025-03-%'").fetchone()[0] == 3
        assert not db.execute("SELECT 1 FROM household_members WHERE name = 'Î.-M.'").fetchone()
    client.close()


def test_succession_recipient_becomes_succession_category(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-23-succession-recipient-to-category'")
        db.execute("INSERT INTO household_members (name) VALUES ('succession')")
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category, paid_by, transfer_to) VALUES (?, ?, ?, ?, ?)",
            [
                ("2025-04-01", 100.0, "food", "Sam", "succession"),
                ("2025-04-02", 50.0, None, "Alex", "Succession"),
                ("2025-04-03", 9.0, "books", "Sam", "Alex"),
            ],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        rows = [tuple(row) for row in db.execute(
            "SELECT spent_on, amount, category, transfer_to FROM expenses WHERE spent_on LIKE '2025-04-%' ORDER BY spent_on"
        )]
        assert rows == [
            ("2025-04-01", 100.0, "succession", None),
            ("2025-04-02", 50.0, "succession", None),
            ("2025-04-03", 9.0, "books", "Alex"),
        ]
        assert tuple(db.execute("SELECT name_en, name_fr FROM categories WHERE category_key = 'succession'").fetchone()) == (
            "Inheritance", "Succession",
        )
        assert not db.execute("SELECT 1 FROM household_members WHERE name = 'succession'").fetchone()
    client.close()


def test_conjointe_is_merged_into_conjoint(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-23-merge-conjointe-into-conjoint'")
        db.executemany("INSERT INTO household_members (name) VALUES (?)", [("conjoint",), ("conjointe",)])
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, paid_by, transfer_to, description) VALUES (?, ?, ?, ?, ?)",
            [
                ("2025-05-01", 10.0, "Sam", "conjointe", "Cadeau pour la conjointe"),
                ("2025-05-02", 20.0, "Conjointe", "Sam", None),
                ("2025-05-03", 30.0, "Sam", "conjoint", None),
            ],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        rows = [tuple(row) for row in db.execute(
            "SELECT paid_by, transfer_to, description FROM expenses WHERE spent_on LIKE '2025-05-%' ORDER BY spent_on"
        )]
        assert rows == [
            ("Sam", "conjoint", "Cadeau pour la conjointe"),
            ("conjoint", "Sam", None),
            ("Sam", "conjoint", None),
        ]
        names = {row["name"] for row in db.execute("SELECT name FROM household_members")}
        assert "conjoint" in names and "conjointe" not in names
    client.close()


def test_entreprise_person_is_renamed_slcti_and_category_is_kept(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-23-rename-entreprise-to-slcti'")
        db.execute("INSERT INTO household_members (name) VALUES ('entreprise')")
        db.execute("INSERT INTO categories (category_key, name_en, name_fr) VALUES ('entreprise', 'Business', 'Entreprise')")
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category, paid_by, transfer_to) VALUES (?, ?, ?, ?, ?)",
            [("2025-06-01", 10.0, "entreprise", "Sam", "entreprise"), ("2025-06-02", 20.0, None, "entreprise", "Sam")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        rows = [tuple(row) for row in db.execute(
            "SELECT category, paid_by, transfer_to FROM expenses WHERE spent_on LIKE '2025-06-%' ORDER BY spent_on"
        )]
        assert rows == [("entreprise", "Sam", "SLCTI"), (None, "SLCTI", "Sam")]
        names = {row["name"] for row in db.execute("SELECT name FROM household_members")}
        assert "SLCTI" in names and "entreprise" not in names
        assert db.execute("SELECT 1 FROM categories WHERE category_key = 'entreprise'").fetchone()
    client.close()


def test_merge_person_does_nothing_without_the_source(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        before = {row["name"] for row in db.execute("SELECT name FROM household_members")}
        assert budget_app._merge_person(db, "nobody", "SLCTI") == 0
        assert {row["name"] for row in db.execute("SELECT name FROM household_members")} == before
    client.close()


def test_categories_and_people_report_how_often_they_are_used(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("admin@example.ca", "correct horse battery", "Sam", "Admin", is_admin=True)
    headers = {"Origin": "http://testserver"}
    assert client.post(
        "/api/login",
        json={"email": "admin@example.ca", "password": "correct horse battery"},
        headers=headers,
    ).status_code == 200
    with budget_app.connect() as db:
        db.execute("INSERT INTO categories (category_key, name_en, name_fr) VALUES ('unused', 'Unused', 'Inutilisée')")
        # Payer and recipient on the same expense counts once
        db.execute("INSERT INTO expenses (spent_on, amount, category, paid_by, transfer_to) VALUES ('2025-01-05', 1, 'food', 'Alex', 'alex')")

    uses = {item["category_key"]: item["usage_count"] for item in client.get("/api/categories").json()}
    assert uses == {"food": 2, "books": 1, "unused": 0}
    people = {item["name"]: item["usage_count"] for item in client.get("/api/household-members").json()}
    # Workbook: Sam pays the food and receives the books; Alex pays the books
    assert people == {"Alex": 2, "Sam": 2, "Sam Admin": 0}
    client.close()


def test_first_names_are_merged_into_full_names(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-24-merge-first-names-into-full-names'")
        db.executemany(
            "INSERT INTO household_members (name) VALUES (?)",
            [("Simon",), ("Julie",), ("Simon Charest",), ("Julie Emond",), ("Carmen & Simon",)],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, paid_by, transfer_to) VALUES (?, ?, ?, ?)",
            [
                ("2025-07-01", 1.0, "Simon", "Julie"),
                ("2025-07-02", 2.0, "julie", "Simon Charest"),
                ("2025-07-03", 3.0, "Sam", "Carmen & Simon"),
            ],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        rows = [tuple(row) for row in db.execute(
            "SELECT paid_by, transfer_to FROM expenses WHERE spent_on LIKE '2025-07-%' ORDER BY spent_on"
        )]
        assert rows == [
            ("Simon Charest", "Julie Emond"),
            ("Julie Emond", "Simon Charest"),
            ("Sam", "Carmen & Simon"),
        ]
        names = {row["name"] for row in db.execute("SELECT name FROM household_members")}
        assert {"Simon Charest", "Julie Emond", "Carmen & Simon"} <= names
        assert not names & {"Simon", "Julie"}
    client.close()


def test_bus_and_transportation_are_merged_into_transit(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-24-merge-bus-and-transportation-into-transit'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [("bus", "Bus", "Autobus"), ("transport", "Transportation", "Transport"), ("taxi", "Taxi", "Taxi")],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [("2025-08-01", 3.5, "bus"), ("2025-08-02", 10.0, "transport"), ("2025-08-03", 20.0, "taxi")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        categories = {row["category_key"]: (row["name_en"], row["name_fr"]) for row in db.execute("SELECT * FROM categories")}
        assert categories["transit"] == ("Transit", "Transport en commun")
        assert "bus" not in categories and "transport" not in categories and "taxi" in categories
        rows = [tuple(row) for row in db.execute(
            "SELECT amount, category FROM expenses WHERE spent_on LIKE '2025-08-%' ORDER BY spent_on"
        )]
        assert rows == [(3.5, "transit"), (10.0, "transit"), (20.0, "taxi")]
    client.close()


def test_merge_categories_does_nothing_without_the_sources(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        assert budget_app._merge_categories(db, ("nothing",), "transit", "Transit", "Transport en commun") == 0
        assert not db.execute("SELECT 1 FROM categories WHERE category_key = 'transit'").fetchone()
    client.close()


def test_medication_is_merged_into_existing_health(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-24-merge-medication-into-health'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [("drug", "Medication", "Médicaments"), ("health", "Health", "Santé")],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [("2025-09-01", 12.0, "drug"), ("2025-09-02", 80.0, "health")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert not db.execute("SELECT 1 FROM categories WHERE category_key = 'drug'").fetchone()
        assert tuple(db.execute("SELECT name_en, name_fr FROM categories WHERE category_key = 'health'").fetchone()) == ("Health", "Santé")
        assert db.execute("SELECT COUNT(*) FROM categories WHERE lower(name_en) = 'health'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*), SUM(amount) FROM expenses WHERE category = 'health' AND spent_on LIKE '2025-09-%'").fetchone()[:] == (2, 92.0)
    client.close()


def test_car_is_merged_into_existing_transportation(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-25-merge-car-into-transportation'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [("car", "Car", "Voiture"), ("transit", "Transportation", "Transport")],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [("2025-11-01", 60.0, "car"), ("2025-11-02", 3.5, "transit")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert not db.execute("SELECT 1 FROM categories WHERE category_key = 'car'").fetchone()
        assert tuple(db.execute("SELECT name_en, name_fr FROM categories WHERE category_key = 'transit'").fetchone()) == ("Transportation", "Transport")
        assert db.execute("SELECT COUNT(*), SUM(amount) FROM expenses WHERE category = 'transit' AND spent_on LIKE '2025-11-%'").fetchone()[:] == (2, 63.5)
    client.close()


def test_order_is_merged_into_existing_restaurant(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-25-merge-order-into-restaurant'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [("order", "Order", "Commande"), ("restaurant", "Restaurant", "Restaurant")],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [("2025-12-01", 30.0, "order"), ("2025-12-02", 20.0, "restaurant")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert not db.execute("SELECT 1 FROM categories WHERE category_key = 'order'").fetchone()
        assert db.execute("SELECT COUNT(*), SUM(amount) FROM expenses WHERE category = 'restaurant' AND spent_on LIKE '2025-12-%'").fetchone()[:] == (2, 50.0)
    client.close()


def test_tax_and_income_are_merged_into_existing_finance(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-25-merge-tax-and-income-into-finance'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [("tax", "Tax", "Impôt"), ("income", "Income", "Revenu"), ("finance", "Finance", "Finances")],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [("2026-01-01", 500.0, "tax"), ("2026-01-02", -100.0, "income"), ("2026-01-03", 10.0, "finance")],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        assert not db.execute("SELECT 1 FROM categories WHERE category_key IN ('tax', 'income')").fetchone()
        assert db.execute("SELECT COUNT(*), SUM(amount) FROM expenses WHERE category = 'finance' AND spent_on LIKE '2026-01-%'").fetchone()[:] == (3, 410.0)
    client.close()


def test_report_lists_what_each_partner_owes_the_other(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("simon@example.ca", "correct horse battery", "Simon", "Charest", is_admin=True)
    budget_app.create_user("julie@example.ca", "correct horse battery", "Julie", "Emond")
    with budget_app.connect() as db:
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category, paid_by, transfer_to) VALUES (?, ?, ?, ?, ?)",
            [
                ("2027-03-01", 100.0, "food", "Simon Charest", "conjoint"),
                ("2027-03-02", -20.0, "food", "Simon Charest", "Conjoint"),
                ("2027-03-03", 30.0, "food", "Simon Charest", "Julie Emond"),
                ("2027-03-04", 60.0, "food", "Julie Emond", "conjoint"),
                ("2027-03-05", 500.0, "food", "Julie Emond", None),
                ("2027-03-06", 999.0, "food", "SLCTI", "conjoint"),
                ("2027-03-07", 7.0, "food", "Julie Emond", "SLCTI"),
            ],
        )
    client.post(
        "/api/login",
        json={"email": "simon@example.ca", "password": "correct horse battery"},
        headers={"Origin": "http://testserver"},
    )
    balances = client.get("/api/expenses", params={"month": "2027-03"}).json()["balances"]
    assert balances == [
        {"debtor": "Julie Emond", "creditor": "Simon Charest", "shared": 40.0, "direct": 30.0, "total": 70.0},
        {"debtor": "Simon Charest", "creditor": "Julie Emond", "shared": 30.0, "direct": 0.0, "total": 30.0},
    ]
    client.close()


def test_categories_are_grouped_into_one_word_categories(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-24-group-categories'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [
                ("transit", "Transit", "Transport en commun"), ("taxi", "Taxi", "Taxi"),
                ("electricity", "Electricity", "Électricité"), ("phone", "Telephone", "Téléphone"),
                ("services", "Services", "Services"), ("miscellaneous", "Miscellaneous", "Divers"),
                ("house", "House", "Maison"), ("tool", "Tool", "Outil"),
            ],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category) VALUES (?, ?, ?)",
            [
                ("2025-10-01", 3.0, "transit"), ("2025-10-02", 15.0, "taxi"),
                ("2025-10-03", 90.0, "electricity"), ("2025-10-04", 40.0, "phone"),
                ("2025-10-05", 7.0, "services"), ("2025-10-06", 25.0, "tool"),
            ],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        categories = {row["category_key"]: (row["name_en"], row["name_fr"]) for row in db.execute("SELECT * FROM categories")}
        assert categories["transit"] == ("Transportation", "Transport")
        assert categories["utilities"] == ("Utilities", "Services")
        assert categories["house"] == ("House", "Maison")
        assert not {"taxi", "electricity", "phone", "services", "tool"} & categories.keys()
        rows = dict(db.execute(
            "SELECT category, SUM(amount) FROM expenses WHERE spent_on LIKE '2025-10-%' GROUP BY category"
        ).fetchall())
        assert rows == {"transit": 18.0, "utilities": 130.0, "miscellaneous": 7.0, "house": 25.0}
    client.close()


def test_grouping_sets_slcti_only_on_the_registration_and_merges_snacks_and_lawyer(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    with budget_app.connect() as db:
        db.execute("DELETE FROM app_metadata WHERE key = 'migration:2026-11-24-group-categories'")
        db.executemany(
            "INSERT INTO categories (category_key, name_en, name_fr) VALUES (?, ?, ?)",
            [
                ("work", "Work", "Travail"), ("entreprise", "Business", "Entreprise"), ("lawyer", "Lawyer", "Avocat"),
                ("succession", "Inheritance", "Succession"), ("snack", "Snack", "Collation"),
                ("restaurant", "Restaurant", "Restaurant"), ("travel", "Travel", "Voyage"),
            ],
        )
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category, supplier, paid_by, transfer_to) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("2018-11-12", 331.0, "entreprise", "Registre des entreprises du Québec", "Sam", "Alex"),
                ("2026-09-08", 643.97, "work", "Air Canada", "Sam", None),
                ("2018-08-28", 91.87, "work", "Canadian Tire", "Sam", "Alex"),
                ("2025-11-03", 70.0, "lawyer", "Excelsior Avocats", "Sam", None),
                ("2025-11-04", 4.0, "snack", "Dépanneur", "Sam", None),
            ],
        )
    budget_app.initialize_database()
    with budget_app.connect() as db:
        rows = {row["supplier"]: (row["category"], row["transfer_to"]) for row in db.execute(
            "SELECT supplier, category, transfer_to FROM expenses WHERE supplier IS NOT NULL AND supplier <> 'Market' AND supplier <> 'Cafe'"
        )}
        assert rows == {
            "Registre des entreprises du Québec": ("miscellaneous", "SLCTI"),
            "Air Canada": ("travel", None),
            "Canadian Tire": ("miscellaneous", "Alex"),
            "Excelsior Avocats": ("succession", None),
            "Dépanneur": ("restaurant", None),
        }
        keys = {row["category_key"] for row in db.execute("SELECT category_key FROM categories")}
        assert not {"work", "entreprise", "lawyer", "snack"} & keys
    client.close()


def test_expense_total_covers_every_page_of_the_filtered_selection(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("simon@example.ca", "correct horse battery", "Simon", "Charest", is_admin=True)
    with budget_app.connect() as db:
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, category, supplier, paid_by) VALUES (?, ?, ?, ?, ?)",
            [(f"2027-04-{day:02d}", float(day), "food", "Market" if day % 2 else "Cafe", "Simon Charest")
             for day in range(1, 26)],
        )
    client.post(
        "/api/login",
        json={"email": "simon@example.ca", "password": "correct horse battery"},
        headers={"Origin": "http://testserver"},
    )
    for page in (1, 2, 3):
        data = client.get("/api/expenses", params={"month": "2027-04", "page": page}).json()
        assert data["count"] == 25
        assert data["total"] == sum(range(1, 26))
    filtered = client.get(
        "/api/expenses", params={"month": "2027-04", "filter_supplier": "Market", "page": 2}
    ).json()
    assert len(filtered["items"]) == 3
    assert filtered["count"] == 13
    assert filtered["total"] == sum(range(1, 26, 2))


def test_suggestions_complete_typed_text_from_existing_values(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    budget_app.create_user("simon@example.ca", "correct horse battery", "Simon", "Charest", is_admin=True)
    with budget_app.connect() as db:
        db.executemany(
            "INSERT INTO expenses (spent_on, amount, supplier, description) VALUES (?, ?, ?, ?)",
            [
                ("2027-05-01", 125.0, "Pascale Robitaille", "Sexologie"),
                ("2027-05-02", 125.0, "Pascale Robitaille", "Sexologie"),
                ("2027-05-03", 10.0, "Chez Pascale", "Café"),
                ("2027-05-04", 10.0, "100%_Bio", None),
            ],
        )
    assert client.get("/api/suggestions", params={"field": "supplier", "q": "pas"}).status_code == 401
    client.post(
        "/api/login",
        json={"email": "simon@example.ca", "password": "correct horse battery"},
        headers={"Origin": "http://testserver"},
    )
    assert client.get("/api/suggestions", params={"field": "supplier", "q": "pascale"}).json() == [
        "Pascale Robitaille", "Chez Pascale",
    ]
    assert client.get("/api/suggestions", params={"field": "description", "q": "sexo"}).json() == ["Sexologie"]
    assert client.get("/api/suggestions", params={"field": "supplier", "q": "Pascale Robitaille"}).json() == []
    assert client.get("/api/suggestions", params={"field": "supplier", "q": "%_"}).json() == ["100%_Bio"]
    assert client.get("/api/suggestions", params={"field": "paid_by", "q": "Simon"}).status_code == 422


def test_every_response_asks_search_engines_not_to_index(monkeypatch, tmp_path):
    budget_app, client = create_test_app(monkeypatch, tmp_path)
    for path in ("/", "/static/app.js", "/api/me", "/robots.txt", "/missing"):
        response = client.get(path)
        assert "noindex" in response.headers["X-Robots-Tag"], path
        assert response.headers["Referrer-Policy"] == "no-referrer", path
    # Crawlers must be allowed in, or they never see the noindex header
    assert "Disallow: /" not in client.get("/robots.txt").text
    assert '<meta name="robots" content="noindex' in client.get("/").text
    client.close()
