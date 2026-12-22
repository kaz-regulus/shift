from __future__ import annotations

import sqlalchemy as sa

from shift_planner.db import dispose_database, get_engine, initialize_database


def test_existing_database_adds_missing_employee_employment_dates(app) -> None:
    config = app.config["APP_CONFIG"]
    with app.app_context():
        with get_engine().begin() as connection:
            connection.exec_driver_sql("ALTER TABLE employees DROP COLUMN hired_on")
            connection.exec_driver_sql("ALTER TABLE employees DROP COLUMN retired_on")
            connection.exec_driver_sql(
                "UPDATE alembic_version SET version_num = '0016_employee_auto_half_day'"
            )

        dispose_database()
        initialize_database(config)

        columns = {
            column["name"] for column in sa.inspect(get_engine()).get_columns("employees")
        }
        assert {"hired_on", "retired_on"} <= columns
        with get_engine().connect() as connection:
            version = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert version == "0018_employee_ignore_holiday_target"
