from __future__ import annotations

import sqlalchemy as sa

from shift_planner.db import dispose_database, get_engine, initialize_database


def test_existing_database_adds_missing_employee_employment_dates(app, simple_period) -> None:
    config = app.config["APP_CONFIG"]
    with app.app_context():
        with get_engine().begin() as connection:
            connection.exec_driver_sql("DROP TABLE staffing_exceptions")
            connection.exec_driver_sql("ALTER TABLE employees DROP COLUMN remembered_settings")
            connection.exec_driver_sql("ALTER TABLE employees DROP COLUMN hidden_from_list")
            connection.exec_driver_sql("ALTER TABLE employees DROP COLUMN hired_on")
            connection.exec_driver_sql("ALTER TABLE employees DROP COLUMN retired_on")
            connection.exec_driver_sql("ALTER TABLE schedule_versions DROP COLUMN condition_snapshot")
            connection.exec_driver_sql(
                "UPDATE alembic_version SET version_num = '0016_employee_auto_half_day'"
            )

        dispose_database()
        initialize_database(config)

        columns = {
            column["name"] for column in sa.inspect(get_engine()).get_columns("employees")
        }
        assert {"hired_on", "retired_on"} <= columns
        assert any(
            column["name"] == "condition_snapshot" and column["nullable"]
            for column in sa.inspect(get_engine()).get_columns("schedule_versions")
        )
        with get_engine().connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM staffing_exceptions").scalar_one() == 0
            assert connection.exec_driver_sql(
                "SELECT requires_one_staffing FROM shift_types WHERE code = '3_DAY'"
            ).scalar_one() == 1
            version = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            assert connection.exec_driver_sql(
                "SELECT DISTINCT remembered_settings FROM employees"
            ).scalars().all() == ["{}"]
            assert connection.exec_driver_sql("SELECT DISTINCT hidden_from_list FROM employees").scalars().all() == [0]
        assert version == "0024_employee_visibility"
