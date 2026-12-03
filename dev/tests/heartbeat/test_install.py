"""kanban-heartbeat Task 2 fix round: the cron install and status edges (REQ-001, NFR-005)."""


def _jobs():
    from cron.jobs import list_jobs

    return list_jobs(include_disabled=True)


def test_install_explicit_empty_deliver_list_delivers_locally(hb_env, load_plugin):
    from cron.jobs import use_cron_store

    with use_cron_store(hb_env.hermes_home):
        load_plugin({"deliver": []}).cli("install")
        (job,) = _jobs()

    assert job["deliver"] == "local"


def test_install_new_job_is_registered_with_the_cron_provider(hb_env, load_plugin, monkeypatch):
    import cron.scheduler_provider as provider
    from cron.jobs import use_cron_store

    registered = []

    class Provider:
        def register_job(self, job):
            registered.append(job["id"])

    monkeypatch.setattr(provider, "resolve_cron_scheduler", lambda: Provider())
    with use_cron_store(hb_env.hermes_home):
        load_plugin().cli("install")
        (job,) = _jobs()

    assert registered == [job["id"]]


def test_status_foreign_job_named_heartbeat_is_a_conflict_not_installed(hb_env, load_plugin):
    from cron.jobs import create_job, use_cron_store

    with use_cron_store(hb_env.hermes_home):
        mine = create_job("check my heart rate", "every 1h", name="heartbeat")
        out = load_plugin().cli("status")

    assert "conflict" in out and mine["id"] in out
    assert "cron job: installed" not in out
