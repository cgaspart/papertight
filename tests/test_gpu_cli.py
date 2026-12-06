import io
import json
import subprocess
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from classeur.gpu import ImageUnavailable, UnclearFailure, runpod, vast
from classeur.gpu.__main__ import cmd_down, cmd_up, host_cuda, pick
from classeur.gpu.recipes import RECIPES
from classeur.gpu.session import Session, load_session, save_session


@pytest.fixture
def rental_key(tmp_path, monkeypatch):
    import classeur.gpu.__main__ as cli
    key = tmp_path / "rental_key"
    key.write_text("stands in for the rental key")
    monkeypatch.setattr(cli, "RENTAL_KEY", str(key))
    return key


def recorder(reply):
    seen = {}

    def http(method, url, body, headers, timeout):
        seen.update(method=method, url=url, body=body, auth=headers.get("Authorization"))
        return reply
    return seen, http


def test_create_instance_rents_the_offer():
    seen, http = recorder({"success": True, "new_contract": 7835610})
    recipe = RECIPES["olmocr"]
    assert vast.create_instance("vast:123", recipe, bid=0.35, api_key="k", http=http) == "7835610"
    assert (seen["method"], seen["url"], seen["auth"]) == ("PUT", "https://console.vast.ai/api/v0/asks/123/", "Bearer k")
    assert seen["body"] == {"client_id": "me", "image": recipe.image, "disk": recipe.disk_gb, "runtype": "ssh",
                            "onstart": recipe.onstart, "price": 0.35}


def test_a_rental_carries_a_label_to_find_it_by():
    seen, http = recorder({"new_contract": 1})
    vast.create_instance("vast:123", RECIPES["olmocr"], bid=None, api_key="k", http=http, label="classeur-ab12")
    assert seen["body"]["label"] == "classeur-ab12"
    seen, http = recorder({"instances": [{"id": 1, "label": "classeur-ab12"}, {"id": 2, "label": "other"},
                                         {"id": 3, "label": None}]})
    assert vast.labelled("classeur-ab12", "k", http=http) == ["1"]
    assert (seen["method"], seen["url"]) == ("GET", "https://console.vast.ai/api/v1/instances/")


def test_a_rental_whose_reply_was_lost_is_found_and_destroyed(data_dir, rental_key, monkeypatch):
    # Review probe D: Vast made the rental but its reply timed out, so no session held it and it billed on.
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    made, destroyed = {}, []

    def create_instance(offer_id, recipe, bid, api_key, *, label=None):
        made[label] = "62000001"
        raise TimeoutError("The read operation timed out")
    monkeypatch.setattr(cli.vast, "create_instance", create_instance)
    monkeypatch.setattr(cli.vast, "labelled", lambda label, api_key: [made[label]] if label in made else [])
    monkeypatch.setattr(cli.vast, "destroy_instance", lambda iid, api_key: destroyed.append(iid))
    with pytest.raises(RuntimeError, match="destroyed the rental Vast made anyway"):
        cli.create("vast:123", RECIPES["paddleocr-vl"], None, sleep=lambda s: None)
    assert destroyed == ["62000001"] and all(label.startswith("classeur-") for label in made)

    def refused(*args, **kwargs):  # a refusal rents nothing: nothing to look for
        raise RuntimeError("HTTP 400: no_such_ask")
    monkeypatch.setattr(cli.vast, "create_instance", refused)
    monkeypatch.setattr(cli.vast, "labelled", lambda *a: pytest.fail("a refused rental was looked for"))
    with pytest.raises(RuntimeError, match="^HTTP 400"):
        cli.create("vast:123", RECIPES["paddleocr-vl"], None, sleep=lambda s: None)


def test_no_rental_without_the_rental_key(data_dir, monkeypatch, tmp_path):
    # Rentals sign in with a key of their own, never your SSH agent (review, 2026-11-23). Without it, SSH would fail
    # on every host after paying for it, and each host would be blamed.
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setattr(cli, "RENTAL_KEY", str(tmp_path / "missing"))
    monkeypatch.setattr(cli.vast, "create_instance", lambda *a, **k: pytest.fail("rented without a key"))
    with pytest.raises(SystemExit, match="classeur_rental"):
        cli.create("vast:123", RECIPES["paddleocr-vl"], None)


def test_on_demand_rental_sends_no_bid():
    seen, http = recorder({"new_contract": 1})
    vast.create_instance("vast:123", RECIPES["olmocr"], bid=None, api_key="k", http=http)
    assert "price" not in seen["body"]


def test_vast_offers_only_hosts_that_can_run_the_image():
    raw = {"id": 61908304, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "dph_total": 0.42,
           "min_bid": 0.3, "geolocation": "Quebec, CA", "reliability2": 0.99}
    seen, http = recorder({"offers": [raw]})
    [offer] = vast.offers("RTX 4090", "on-demand", RECIPES["olmocr"], http=http)
    assert (seen["body"]["cuda_max_good"], seen["body"]["disk_space"], seen["body"]["type"]) == (
        {"gte": 13.0}, {"gte": 60}, "on-demand")
    assert (offer.provider, offer.offer_id, offer.price_per_gpu_hr, offer.tier) == ("vast", "vast:61908304", 0.42, "on-demand")


def test_vast_instance_has_an_ssh_address_once_running():
    assert vast.ssh_address({"actual_status": "loading", "ssh_host": "ssh5.vast.ai", "ssh_port": 31022}) is None
    assert vast.ssh_address({"actual_status": "running", "ssh_host": "ssh5.vast.ai", "ssh_port": 31022}) == (
        "ssh5.vast.ai", 31022)
    with pytest.raises(RuntimeError, match="exited"):
        vast.ssh_address({"actual_status": "exited"})


def test_destroying_an_instance_that_is_already_gone_is_fine():
    def http(method, url, body, headers, timeout):
        raise RuntimeError('HTTP 404: {"error": "no_such_instance"}')
    vast.destroy_instance("7835610", api_key="k", http=http)


def test_runpod_pod_gets_ssh_with_our_key():
    seen, http = recorder({"id": "abc123", "status": "PROVISIONING"})
    recipe = RECIPES["olmocr"]
    assert runpod.create_pod("NVIDIA GeForce RTX 4090", recipe, "ssh-ed25519 AAAA", api_key="k", http=http) == "abc123"
    assert (seen["method"], seen["url"], seen["auth"]) == ("POST", "https://api.runpod.io/v2/pods", "Bearer k")
    body = seen["body"]
    assert (body["gpu"], body["cloud"], body["ports"], body["disk"]) == (
        {"id": "NVIDIA GeForce RTX 4090", "count": 1}, "SECURE", ["22/tcp"], recipe.disk_gb)
    assert body["env"] == {"PUBLIC_KEY": "ssh-ed25519 AAAA"} and recipe.onstart in body["entrypoint"][-1]


def test_runpod_pod_has_an_ssh_address_once_direct_ssh_is_up():
    assert runpod.ssh_address({"status": "STARTING", "ssh": {"direct": None}}) is None
    direct = {"host": "195.26.233.3", "port": 34446, "username": "root"}
    assert runpod.ssh_address({"status": "RUNNING", "ssh": {"direct": direct}}) == ("195.26.233.3", 34446)
    with pytest.raises(RuntimeError, match="ERROR"):
        runpod.ssh_address({"status": "ERROR"})


def test_host_cuda_is_read_from_nvidia_smi():
    header = "| NVIDIA-SMI 580.95.05    Driver Version: 580.95.05    CUDA Version: 12.8     |"
    assert host_cuda(header) == 12.8 and host_cuda("no driver") is None


OFFER = SimpleNamespace(provider="vast", tier="interruptible", gpu="RTX-4090", price_per_gpu_hr=0.35,
                        offer_id="vast:123", fine_print="")
RUNPOD = SimpleNamespace(provider="runpod", tier="on-demand", gpu="RTX-4090", price_per_gpu_hr=0.59,
                         offer_id="runpod:NVIDIA GeForce RTX 4090", fine_print="secure cloud · stock high")


def never_running(s):
    raise TimeoutError("still loading")


def test_up_saves_the_rental_before_waiting(data_dir):
    with pytest.raises(TimeoutError):
        cmd_up("olmocr", "RTX 4090", scan=lambda gpu: [OFFER], create=lambda offer_id, recipe, bid: "7835610",
               wait_running=never_running, wait_ssh=None, wait_health=None, now=lambda: 100.0)
    s = load_session()
    assert (s.provider, s.instance_id, s.price_per_hr, s.created_at) == ("vast", "7835610", 0.35, 100.0)


def test_up_rents_the_cheapest_offer_across_providers(data_dir):
    vast_on_demand = SimpleNamespace(**{**vars(OFFER), "tier": "on-demand", "price_per_gpu_hr": 0.69})
    community = SimpleNamespace(**{**vars(RUNPOD), "price_per_gpu_hr": 0.34, "fine_print": "community cloud · stock low"})
    with pytest.raises(TimeoutError):
        cmd_up("olmocr", "RTX 4090", tier="on-demand", scan=lambda gpu: [vast_on_demand, RUNPOD, community],
               create=lambda offer_id, recipe, bid: "abc123", wait_running=never_running, wait_ssh=None, wait_health=None)
    s = load_session()
    assert (s.provider, s.instance_id, s.price_per_hr) == ("runpod", "abc123", 0.59)


def test_up_rents_a_fast_host_first_then_the_cheapest(data_dir):
    # 2026-11-27: 4 of 6 failed rentals were hosts still downloading the 11.7 GB image. Slower hosts stay as a fallback.
    slow = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:1", "price_per_gpu_hr": 0.22, "inet_down": 600.0})
    fast = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:2", "price_per_gpu_hr": 0.31, "inet_down": 1500.0})
    dear = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:3", "price_per_gpu_hr": 0.45, "inet_down": 4000.0})
    assert [o.offer_id for o in pick([slow, dear, fast], OFFER.tier)] == ["vast:2", "vast:3", "vast:1"]


def test_vast_offers_carry_the_hosts_download_speed():
    def http(method, url, body, headers, timeout):
        return {"offers": [{"id": 9, "gpu_name": "RTX 3090", "num_gpus": 1, "gpu_ram": 24576, "dph_total": 0.3,
                            "geolocation": "Poland, PL", "inet_down": 1830.5}]}
    [offer] = vast.offers("RTX 3090", "on-demand", RECIPES["paddleocr-vl"], http=http)
    assert (offer.offer_id, offer.inet_down) == ("vast:9", 1830.5)


def test_up_refuses_while_a_gpu_is_rented(data_dir):
    save_session(Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host=None, ssh_port=22,
                         gpu="RTX-4090", price_per_hr=0.35, instance_id="1"))
    with pytest.raises(SystemExit, match="gpu down"):
        cmd_up("olmocr", "RTX 4090", scan=None, create=None, wait_running=None, wait_ssh=None, wait_health=None)


def test_down_destroys_and_forgets(data_dir):
    save_session(Session(provider="runpod", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                         gpu="RTX-4090", price_per_hr=0.59, instance_id="abc123"))
    destroyed = []
    cmd_down(destroy=lambda s: destroyed.append((s.provider, s.instance_id)))
    assert destroyed == [("runpod", "abc123")] and load_session() is None


def test_down_forgets_the_rentals_host_keys(data_dir):
    # Vast hands the same proxy host:port to later rentals, each with a new key.
    (data_dir / "gpu_known_hosts-vast-7835610").write_text("[ssh5.vast.ai]:31022 ssh-ed25519 AAAA\n")
    (data_dir / "gpu_known_hosts-vast-61968564").write_text("[ssh6.vast.ai]:40000 ssh-ed25519 AAAA\n")
    save_session(Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="ssh5.vast.ai", ssh_port=31022,
                         gpu="RTX-4090", price_per_hr=0.35, instance_id="7835610"))
    cmd_down(destroy=lambda s: None)
    assert sorted(p.name for p in data_dir.glob("gpu_known_hosts*")) == ["gpu_known_hosts-vast-61968564"]


def test_up_moves_on_when_someone_else_just_took_the_offer(data_dir):
    # Vast's search lags behind rentals: the cheapest offer can be gone by the time we ask for it.
    taken = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:1", "price_per_gpu_hr": 0.30})
    asked = []

    def create(offer_id, recipe, bid):
        asked.append(offer_id)
        if offer_id == "vast:1":
            raise RuntimeError('HTTP 400: {"error": "invalid_args", "msg": "no_such_ask"}')
        return "7835610"
    with pytest.raises(TimeoutError):
        cmd_up("olmocr", "RTX 4090", scan=lambda gpu: [taken, OFFER], create=create, wait_running=never_running,
               wait_ssh=None, wait_health=None)
    assert asked == ["vast:1", "vast:123"] and load_session().instance_id == "7835610"


def test_vast_offers_only_reliable_hosts_with_fast_downloads():
    # A cheap host on a slow line spends the rental downloading the model, and an unreliable one goes offline.
    seen, http = recorder({"offers": []})
    vast.offers("RTX 3090", "on-demand", RECIPES["paddleocr-vl"], http=http)
    assert (seen["body"]["reliability2"], seen["body"]["inet_down"]) == ({"gte": 0.98}, {"gte": 500})


def test_up_says_nothing_was_rented_when_the_rental_is_refused(data_dir, monkeypatch):
    # Parallel runs read this line to know whether `gpu down` has anything to return.
    import classeur.gpu.__main__ as cli

    def refused(offer_id, recipe, bid):
        raise RuntimeError('HTTP 400: {"msg": "no_such_ask"}')
    monkeypatch.setattr(cli, "find_offers", lambda gpu, tier, recipe: [OFFER])
    monkeypatch.setattr(cli, "create", refused)
    with pytest.raises(SystemExit, match="Nothing was rented"):
        cli.main(["up", "olmocr", "RTX 4090"])


def test_a_host_that_cannot_start_the_container_fails_at_once():
    # Seen on a Vast host whose GPU setup was broken: the instance sat at "created" with this message.
    broken = {"actual_status": "created", "status_msg": "Error response from daemon: failed to create task for "
              "container: failed to create shim task: OCI runtime create failed: unresolvable CDI devices"}
    with pytest.raises(RuntimeError, match="could not start"):
        vast.ssh_address(broken)


def test_a_host_that_failed_to_start_is_not_rented_again(data_dir, monkeypatch):
    import opengpu.scan
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setattr(cli.vast, "get_instance", lambda instance_id, api_key: {"actual_status": "offline",
                                                                                "machine_id": 28421})
    with pytest.raises(RuntimeError, match="offline"):
        cli.wait_running(Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host=None, ssh_port=22,
                                 gpu="RTX-4090", price_per_hr=0.35, instance_id="1"))
    searched = {}
    monkeypatch.setattr(cli.vast, "offers", lambda gpu, tier, recipe, avoid=(): searched.update(avoid=avoid) or [])
    monkeypatch.setattr(opengpu.scan, "scan", lambda *args, **kwargs: SimpleNamespace(offers=[]))
    cli.find_offers("RTX 4090", "on-demand", RECIPES["olmocr"])
    assert searched["avoid"] == [28421]


def test_vast_search_leaves_out_hosts_to_avoid():
    seen, http = recorder({"offers": []})
    vast.offers("RTX 4090", "on-demand", RECIPES["olmocr"], http=http, avoid=[28421])
    assert seen["body"]["machine_id"] == {"notin": [28421]}


def test_a_host_still_loading_when_we_give_up_is_not_rented_again(data_dir, monkeypatch):
    # Seen in Task 10: a host still pulling the engine image after 20 minutes, where others took 5–10.
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setattr(cli.vast, "get_instance", lambda instance_id, api_key: {"actual_status": "loading",
                                                                                "machine_id": 134629})

    def gives_up(check, what, timeout):
        check()
        raise TimeoutError(f"{what}: not ready after {timeout / 60:.0f} min")
    monkeypatch.setattr(cli, "until", gives_up)
    with pytest.raises(TimeoutError):
        cli.wait_running(Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host=None, ssh_port=22,
                                 gpu="RTX-4090", price_per_hr=0.35, instance_id="1"))
    assert cli.avoided() == [134629]


def test_up_reports_a_host_that_stops_answering_ssh(data_dir, monkeypatch):
    # Seen in Task 10: the CUDA check's ssh timed out; `gpu up` must destroy the rental and exit cleanly.
    import classeur.gpu.__main__ as cli

    destroyed = []

    def stuck(s):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=30)
    monkeypatch.setattr(cli, "find_offers", lambda gpu, tier, recipe: [OFFER])
    monkeypatch.setattr(cli, "create", lambda offer_id, recipe, bid: "1")
    monkeypatch.setattr(cli, "destroy", lambda s: destroyed.append(s.instance_id))
    monkeypatch.setattr(cli, "wait_running", lambda s: ("ssh5.vast.ai", 31022))
    monkeypatch.setattr(cli, "wait_ssh", stuck)
    with pytest.raises(SystemExit, match="timed out"):
        cli.main(["up", "olmocr", "RTX 4090"])
    assert destroyed == ["1"] and load_session() is None


def test_vast_offers_leave_out_mainland_china():
    # Seen in Task 10: hosts there reached huggingface.co slowly or not at all, and every engine downloads its model.
    def offer(id, where):
        return {"id": id, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "dph_total": 0.36, "min_bid": 0.3,
                "geolocation": where, "reliability2": 0.99}
    seen, http = recorder({"offers": [offer(1, "Zhejiang, CN"), offer(2, "Taiwan, TW"), offer(3, "Texas, US")]})
    assert [o.offer_id for o in vast.offers("RTX 4090", "on-demand", RECIPES["olmocr"], http=http)] == ["vast:2", "vast:3"]


def test_the_avoid_list_is_not_taken_for_a_rental(data_dir):
    # data/gpu-<name>.json files are rentals (the monitor lists them all), so the list lives elsewhere.
    import classeur.gpu.__main__ as cli
    cli.avoid(28421)
    assert cli.avoided() == [28421] and list(data_dir.glob("gpu-*.json")) == []


def test_avoid_list_expires_and_reads_legacy_list(data_dir):
    import classeur.gpu.__main__ as cli
    (data_dir / "vast-avoid.json").write_text("[28421]")
    assert cli.avoided(now=lambda: 1000.0) == [28421]
    cli.avoid(99999, ttl=60, now=lambda: 1000.0)
    assert cli.avoided(now=lambda: 1030.0) == [28421, 99999]
    assert cli.avoided(now=lambda: 1061.0) == []


@pytest.mark.parametrize("msg, fault", [
    ("Error response from daemon: pull access denied for ghcr.io/x/y, repository does not exist", ImageUnavailable),
    ("manifest unknown", ImageUnavailable),
    ("Error response from daemon: Head https://ghcr.io/v2/x/y/manifests/v1: unauthorized", ImageUnavailable),
    ("Error response from daemon: invalid reference format", ImageUnavailable),
    ("OCI runtime create failed: unresolvable CDI devices", None),
    ("no space left on device", None),
    ("docker_build() error writing dockerfile", None),
    ("Error pulling image: timeout", UnclearFailure),
    ("Error response from daemon: Get https://ghcr.io/v2/: net/http: TLS handshake timeout", UnclearFailure),
])
def test_vast_status_messages_say_whose_fault_it_is(msg, fault):
    # The registry refusing our image is ours (no host to blame); a broken GPU runtime or full disk is the host's;
    # a failed download could be either (review, 2026-11-23).
    with pytest.raises(RuntimeError) as failed:
        vast.ssh_address({"actual_status": "loading", "status_msg": msg})
    assert type(failed.value) is (fault or RuntimeError) and msg[:30] in str(failed.value)
    # A running instance with an SSH endpoint is ready even if an old message lingered.
    assert vast.ssh_address({"actual_status": "running", "ssh_host": "h", "ssh_port": 22, "status_msg": msg}) == ("h", 22)


def three_offers():
    return [SimpleNamespace(**{**vars(OFFER), "offer_id": f"vast:{i}", "price_per_gpu_hr": 0.2 + i / 100}) for i in (1, 2, 3)]


def test_an_image_the_registry_refuses_stops_up_without_blaming_any_host(data_dir):
    # Every host would fail the same way: renting two more and avoiding three healthy hosts helps nobody.
    created, destroyed, avoided_ids = [], [], []

    def wait_running(s):
        s.machine_id = 100 + len(created)
        vast.ssh_address({"actual_status": "loading", "status_msg": "Error response from daemon: pull access denied"})

    with pytest.raises(ImageUnavailable):
        cmd_up("paddleocr-vl", "RTX 3090", scan=lambda gpu: three_offers(),
               create=lambda oid, recipe, bid: created.append(oid) or f"i{len(created)}",
               destroy=lambda s: destroyed.append(s.instance_id), on_avoid=avoided_ids.append,
               wait_running=wait_running, wait_ssh=None, wait_health=None)
    assert created == ["vast:1"] and destroyed == ["i1"] and avoided_ids == [] and load_session() is None


def up_where_the_engine_dies_on(dying, events):
    def wait_running(s):
        s.machine_id = 100 + int(s.offer_id.split(":")[1])
        return ("ssh5.vast.ai", 31022)

    def wait_health(s, recipe):
        if s.offer_id in dying:
            raise UnclearFailure("The paddleocr-vl engine died at startup (exit 1)")
        events.append(("ready", s.offer_id))

    return cmd_up("paddleocr-vl", "RTX 3090", scan=lambda gpu: three_offers(),
                  create=lambda oid, recipe, bid: f"inst-{oid}",
                  destroy=lambda s: events.append(("destroy", s.instance_id)),
                  on_avoid=lambda m: events.append(("avoid", m)), wait_running=wait_running,
                  wait_ssh=lambda s: None, wait_health=wait_health)


def test_an_engine_that_dies_on_every_host_blames_none_of_them(data_dir):
    events = []
    with pytest.raises(UnclearFailure):
        up_where_the_engine_dies_on({"vast:1", "vast:2", "vast:3"}, events)
    assert [e for e in events if e[0] == "avoid"] == [] and len(events) == 3


def test_a_host_whose_engine_died_is_avoided_once_another_host_starts(data_dir):
    events = []
    s = up_where_the_engine_dies_on({"vast:1"}, events)
    assert s.offer_id == "vast:2"
    assert events == [("destroy", "inst-vast:1"), ("ready", "vast:2"), ("avoid", 101)]


def test_an_engine_that_dies_or_never_answers_is_not_proof_against_the_host(monkeypatch):
    import classeur.gpu.__main__ as cli
    s = Session(provider="vast", engine="paddleocr-vl", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-3090", price_per_hr=0.22, instance_id="1")
    dead = lambda *a: subprocess.CompletedProcess(["ssh"], 0, "DEAD exit 1\nTraceback (most recent call last)\n", "")
    with pytest.raises(UnclearFailure, match="died at startup"):
        cli.wait_health(s, RECIPES["paddleocr-vl"], ssh=dead)

    def gives_up(check, what, timeout):
        check()
        raise TimeoutError(f"{what}: not ready after {timeout / 60:.0f} min")
    monkeypatch.setattr(cli, "until", gives_up)
    loading = lambda *a: subprocess.CompletedProcess(["ssh"], 0, "LOADING 0 9000\n", "")
    with pytest.raises(UnclearFailure, match="not ready"):
        cli.wait_health(s, RECIPES["paddleocr-vl"], ssh=loading)


@pytest.mark.parametrize("trouble", [TimeoutError("timed out"), urllib.error.URLError("unreachable"),
                                     ConnectionResetError("reset"), RuntimeError("HTTP 502: Bad Gateway")])
def test_vast_api_trouble_is_no_answer_about_the_host(trouble):
    def http(*args):
        raise trouble
    assert vast.get_instance("1", "k", http=http) is None


def test_a_slow_vast_api_does_not_fail_a_healthy_rental(data_dir, monkeypatch):
    # Review probe C: a Vast API timeout used to destroy a healthy rental and avoid its host.
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    answers = iter([None, {"actual_status": "running", "ssh_host": "h", "ssh_port": 22, "machine_id": 5}, None])
    monkeypatch.setattr(cli.vast, "get_instance", lambda iid, key: next(answers))
    monkeypatch.setattr(cli, "until", lambda check, what, timeout: check() or check())
    s = Session(provider="vast", engine="paddleocr-vl", ssh_user="root", ssh_host=None, ssh_port=22,
                gpu="RTX-3090", price_per_hr=0.22, instance_id="1")
    assert cli.wait_running(s) == ("h", 22) and cli.avoided() == []
    cli._check_vast_alive(s)  # no answer from Vast: not a reason to fail


def test_up_says_what_is_left_whatever_the_error(data_dir, monkeypatch):
    import classeur.gpu.__main__ as cli
    monkeypatch.setattr(cli, "find_offers", lambda gpu, tier, recipe: [OFFER])
    monkeypatch.setattr(cli, "create", lambda offer_id, recipe, bid: "1")
    monkeypatch.setattr(cli, "wait_running", lambda s: (_ for _ in ()).throw(ConnectionResetError("reset by peer")))
    with pytest.raises(SystemExit, match="gpu down"):
        cli.main(["up", "olmocr", "RTX 4090"])


def test_wait_running_fails_fast_when_stuck_at_created(data_dir, monkeypatch):
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setattr(cli.vast, "get_instance", lambda iid, key: {"actual_status": "created", "machine_id": 555})
    t = [0.0]

    def fast_until(check, what, timeout):
        while not (res := check()):
            t[0] += 60.0
        return res
    monkeypatch.setattr(cli, "until", fast_until)
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host=None, ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    with pytest.raises(TimeoutError, match="stuck at created"):
        cli.wait_running(s, clock=lambda: t[0])
    assert t[0] == cli.CREATED_STALL_S and s.machine_id == 555 and cli.avoided() == [555]


def test_wait_running_fails_fast_when_pull_stalls(data_dir, monkeypatch):
    import classeur.gpu.__main__ as cli
    monkeypatch.setenv("VAST_API_KEY", "k")
    msgs = iter(["Downloading 10%", "Downloading 25%", *["Downloading 25%"] * 10])
    monkeypatch.setattr(cli.vast, "get_instance",
                        lambda iid, key: {"actual_status": "loading", "status_msg": next(msgs), "machine_id": 777})
    t = [0.0]

    def fast_until(check, what, timeout):
        while not (res := check()):
            t[0] += 60.0
        return res
    monkeypatch.setattr(cli, "until", fast_until)
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host=None, ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    with pytest.raises(TimeoutError, match="pull stalled"):
        cli.wait_running(s, clock=lambda: t[0])
    # Progress at t=60 reset the 5-minute stall timer, so it gave up at t=360.
    assert t[0] == 60.0 + cli.PULL_STALL_S and cli.avoided() == [777]


def test_wait_ssh_fails_fast_when_vast_goes_offline(monkeypatch):
    import classeur.gpu.__main__ as cli
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    with pytest.raises(RuntimeError, match="offline"):
        cli.wait_ssh(s, ssh=lambda *a: pytest.fail("should not ssh"),
                     check_alive=lambda s: (_ for _ in ()).throw(RuntimeError("The Vast instance is offline")))


def test_wait_ssh_fails_fast_on_host_key_mismatch():
    import classeur.gpu.__main__ as cli
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    bad = subprocess.CompletedProcess(["ssh"], 255, "", "REMOTE HOST IDENTIFICATION HAS CHANGED!")
    with pytest.raises(RuntimeError, match="host key"):
        cli.wait_ssh(s, ssh=lambda *a: bad, check_alive=None)


def test_wait_ssh_fails_when_host_cannot_reach_huggingface():
    import classeur.gpu.__main__ as cli
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    banner = ("Welcome to vast.ai. If authentication fails, try again after a few seconds, "
              "and double check your ssh key.\nHave fun!\n")

    def fake_ssh(session, cmd, timeout):
        if cmd == "true":
            return subprocess.CompletedProcess(["ssh"], 0, "", "")
        if cmd == "nvidia-smi":
            return subprocess.CompletedProcess(["ssh"], 0, "CUDA Version: 13.0", "")
        return subprocess.CompletedProcess(["ssh"], 28, "", banner + "curl: (28) Connection timed out after 10000 milliseconds")
    with pytest.raises(RuntimeError, match=r"cannot reach https://huggingface\.co/.*Connection timed out after 10000 milliseconds"):
        cli.wait_ssh(s, ssh=fake_ssh, check_alive=None)


def test_wait_health_fails_at_once_when_engine_dies(monkeypatch):
    import classeur.gpu.__main__ as cli
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    dead = subprocess.CompletedProcess(["ssh"], 0, "DEAD exit 1\nConnectionError: huggingface.co unreachable\n", "")
    with pytest.raises(RuntimeError, match="died at startup.*huggingface.co"):
        cli.wait_health(s, RECIPES["olmocr"], ssh=lambda *a: dead)


def test_wait_health_fails_on_consecutive_ssh_drops(monkeypatch):
    import classeur.gpu.__main__ as cli

    def fast_until(check, what, timeout):
        while not (res := check()):
            pass
        return res
    monkeypatch.setattr(cli, "until", fast_until)
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    calls = 0

    def drop(*a):
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=30)
    with pytest.raises(RuntimeError, match="Lost SSH"):
        cli.wait_health(s, RECIPES["olmocr"], ssh=drop)
    assert calls == cli.HEALTH_SSH_DROPS


def test_wait_health_fails_when_download_stalls(monkeypatch):
    import classeur.gpu.__main__ as cli
    t = [0.0]

    def fast_until(check, what, timeout):
        while not (res := check()):
            t[0] += 30.0
        return res
    monkeypatch.setattr(cli, "until", fast_until)
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    # Only 5 MB/poll (< 60 MB over 3 min) while VRAM stays 0 -> download stalled.
    rx = [0]

    def trickle(*a):
        rx[0] += 5 * 1024 * 1024
        return subprocess.CompletedProcess(["ssh"], 0, f"LOADING {rx[0]} 0\n", "")
    with pytest.raises(RuntimeError, match="download stalled"):
        cli.wait_health(s, RECIPES["olmocr"], ssh=trickle, clock=lambda: t[0])
    assert t[0] == cli.DOWNLOAD_STALL_WINDOW_S


def test_wait_health_ignores_low_rx_once_vram_is_allocated(monkeypatch):
    import classeur.gpu.__main__ as cli
    t = [0.0]

    def fast_until(check, what, timeout):
        while not (res := check()):
            t[0] += 60.0
        return res
    monkeypatch.setattr(cli, "until", fast_until)
    s = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-4090", price_per_hr=0.35, instance_id="1")
    outputs = iter(["LOADING 100 20000\n"] * 5 + ["READY\n"])
    cli.wait_health(s, RECIPES["olmocr"],
                    ssh=lambda *a: subprocess.CompletedProcess(["ssh"], 0, next(outputs), ""),
                    clock=lambda: t[0])


def test_cmd_up_destroys_avoids_and_rotates_on_startup_failure(data_dir):
    o1 = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:1", "price_per_gpu_hr": 0.30})
    o2 = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:2", "price_per_gpu_hr": 0.35})
    destroyed, avoided_ids = [], []

    def wait_running(s):
        s.machine_id = 1001 if s.offer_id == "vast:1" else 1002
        return ("ssh5.vast.ai", 31022)

    def wait_health(s, recipe):
        if s.offer_id == "vast:1":
            raise RuntimeError("The olmocr engine died at startup (exit 1)")

    s = cmd_up("olmocr", "RTX 4090", scan=lambda gpu: [o1, o2],
               create=lambda oid, recipe, bid: f"inst-{oid}",
               destroy=lambda s: destroyed.append(s.instance_id),
               on_avoid=avoided_ids.append,
               wait_running=wait_running, wait_ssh=lambda s: None, wait_health=wait_health, now=lambda: 50.0)
    assert s.offer_id == "vast:2" and s.engine_ready_at == 50.0
    assert destroyed == ["inst-vast:1"] and avoided_ids == [1001]
    assert load_session().instance_id == "inst-vast:2"


def test_cmd_up_does_not_rotate_a_pinned_offer(data_dir):
    o1 = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:1", "price_per_gpu_hr": 0.30})
    o2 = SimpleNamespace(**{**vars(OFFER), "offer_id": "vast:2", "price_per_gpu_hr": 0.35})
    created, destroyed = [], []
    with pytest.raises(TimeoutError):
        cmd_up("olmocr", "RTX 4090", offer="vast:1", scan=lambda gpu: [o1, o2],
               create=lambda oid, recipe, bid: created.append(oid) or "inst-1",
               destroy=lambda s: destroyed.append(s.instance_id),
               wait_running=never_running, wait_ssh=None, wait_health=None)
    assert created == ["vast:1"] and destroyed == ["inst-1"] and load_session() is None


def test_cmd_up_keeps_session_if_destroy_fails(data_dir):
    with pytest.raises(RuntimeError, match="HTTP 500"):
        cmd_up("olmocr", "RTX 4090", scan=lambda gpu: [OFFER],
               create=lambda oid, recipe, bid: "inst-1",
               destroy=lambda s: (_ for _ in ()).throw(RuntimeError("HTTP 500")),
               wait_running=never_running, wait_ssh=None, wait_health=None)
    assert load_session().instance_id == "inst-1"


def test_paddle_onstart_watches_vlm_pid_and_all_recipes_parse_in_sh():
    for recipe in RECIPES.values():
        res = subprocess.run(["sh", "-n", "-c", recipe.onstart], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        assert "/root/engine.exit" in recipe.onstart and "/root/engine.pid" in recipe.onstart
    assert 'kill -0 "$VLM_PID"' in RECIPES["paddleocr-vl"].onstart


def test_the_reader_box_starts_the_embedder_first_and_outside_the_readers_health():
    recipe = RECIPES["paddleocr-vl"]
    assert recipe.onstart.index("/opt/llama/llama-server") < recipe.onstart.index("paddlex_genai_server")
    assert recipe.embed_port == 8081 and "8081" not in recipe.health


def test_the_paddle_engine_stops_whole_when_either_half_dies(tmp_path):
    # Review, 2026-11-23: PaddleX kept answering /docs with its VLM dead, so scans went on to a broken engine.
    # Stand-ins: the "VLM" dies after a second; the "server" would run for a minute.
    from classeur.gpu.recipes import _until_either_exits
    script = (f"sleep 1 & VLM_PID=$!; sleep 60 & SERVE_PID=$!; echo $SERVE_PID > {tmp_path}/serve; "
              f"{_until_either_exits('VLM_PID', 'SERVE_PID')}")
    ran = subprocess.run(["sh", "-c", script], timeout=15)
    stat = Path(f"/proc/{(tmp_path / 'serve').read_text().strip()}/stat")
    assert ran.returncode == 1 and (not stat.exists() or stat.read_text().split()[2] == "Z")  # the server went too
    assert _until_either_exits("VLM_PID", "SERVE_PID") in RECIPES["paddleocr-vl"].onstart


def test_a_rental_never_hands_a_registry_login_to_the_host(data_dir, rental_key, monkeypatch):
    # Review, 2026-11-23: GHCR_TOKEN went to every rented host's Docker as image_login. The image is public now.
    import classeur.gpu.__main__ as cli
    sent = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    monkeypatch.setattr("classeur.http.urllib.request.urlopen",
                        lambda req, timeout: sent.append(json.loads(req.data)) or Reply(b'{"new_contract": 1}'))
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("GHCR_TOKEN", "tok")
    assert cli.create("vast:123", RECIPES["paddleocr-vl"], None) == "1"
    assert "image_login" not in sent[0] and "tok" not in json.dumps(sent)


def test_runpod_is_not_searched_until_its_path_is_verified(data_dir, monkeypatch):
    # "No runpod" (2026-11-22): with RUNPOD_API_KEY set, automatic renting could otherwise pick a pod that was never
    # tried and that the default engine's image can't start.
    import opengpu.scan
    import classeur.gpu.__main__ as cli
    monkeypatch.setattr(cli.vast, "offers", lambda gpu, tier, recipe, avoid=(): [OFFER])
    monkeypatch.setattr(opengpu.scan, "scan", lambda *a, **k: pytest.fail("RunPod was searched"))
    assert cli.find_offers("RTX 3090", "on-demand", RECIPES["paddleocr-vl"]) == [OFFER]


def test_the_default_engine_image_cannot_change_under_us():
    # Review, 2026-11-23: a tag can be pushed over, a digest can't. GitHub lists one version of this image, pushed
    # 2026-11-22 17:46 UTC, before any rental received the old token that could write packages.
    # 2026-11-30: that image plus the embedder, built from docker/paddleocr-vl-embed on our own server (the push token
    # never reached a rental), on top of the same reader digest.
    assert RECIPES["paddleocr-vl"].image == ("ghcr.io/cgaspart/paddleocr-vl:paddleocr3.8-nvidia-gpu-v1-embed-b12648"
                                             "@sha256:37ccc2ff71f7c47dbdf60f8863d590e3435ae90135429ce23d208804381e1f7e")
    dockerfile = (Path(__file__).parent.parent / "docker" / "paddleocr-vl-embed" / "Dockerfile").read_text()
    assert ("FROM ghcr.io/cgaspart/paddleocr-vl@sha256:3750b1abf4acc6baae319b86691b0c495121306a8a411b86299d394deac93388"
            in dockerfile)


def test_paddle_recipe_uses_prebuilt_image_without_runtime_installs_or_hf_preflight():
    r = RECIPES["paddleocr-vl"]
    assert r.image.startswith("ghcr.io/cgaspart/paddleocr-vl:")
    assert r.preflight_url is None
    assert r.downloads_at_start is False
    assert r.health_timeout_s < 30 * 60
    assert "install_genai_server_deps" not in r.onstart and "paddlex --install" not in r.onstart
    assert "/root/paddleocr-vl.yaml" in r.onstart and "paddlex_genai_server" in r.onstart


def test_wait_ssh_skips_preflight_when_recipe_has_no_preflight_url():
    import classeur.gpu.__main__ as cli
    s = Session(provider="vast", engine="paddleocr-vl", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-3090", price_per_hr=0.22, instance_id="1")
    cmds = []

    def fake_ssh(session, cmd, timeout):
        cmds.append(cmd)
        if cmd == "nvidia-smi":
            return subprocess.CompletedProcess(["ssh"], 0, "CUDA Version: 13.0", "")
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    cli.wait_ssh(s, ssh=fake_ssh, check_alive=None)
    assert cmds == ["true", "nvidia-smi"]


def test_wait_health_skips_download_stall_for_prebuilt_recipe(monkeypatch):
    import classeur.gpu.__main__ as cli
    t, seen_timeout = [0.0], []

    def fast_until(check, what, timeout):
        seen_timeout.append(timeout)
        while not (res := check()):
            t[0] += 60.0
        return res
    monkeypatch.setattr(cli, "until", fast_until)
    s = Session(provider="vast", engine="paddleocr-vl", ssh_user="root", ssh_host="h", ssh_port=22,
                gpu="RTX-3090", price_per_hr=0.22, instance_id="1")
    # 0 bytes received for 5 min (> DOWNLOAD_STALL_WINDOW_S) with empty VRAM must not drop a pre-built image.
    outputs = iter(["LOADING 0 0\n"] * 5 + ["READY\n"])
    cli.wait_health(s, RECIPES["paddleocr-vl"],
                    ssh=lambda *a: subprocess.CompletedProcess(["ssh"], 0, next(outputs), ""),
                    clock=lambda: t[0])
    assert seen_timeout == [RECIPES["paddleocr-vl"].health_timeout_s]


