"""Check PD rendering and diagnostics using synthetic controller events."""

import json, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "source"))
import lab_queue_wait as w
from lab_wait_reason import RESOURCE_REASONS, normalize

NOW = int(time.time())
J = dict(
    state="PD",
    id="51262",
    submitted="2025-11-01T18:53:11",
    partition="pro6000",
    req_node="gpub",
    reason="(Resources)",
)
TRACE = "candidate=-1 sample=10 slots= 0/3:count_or_power 1/0:trio_unproven 2/2:trio_unproven 3/1:count_or_power"


def event(body, t=NOW):
    return json.dumps(
        dict(
            __REALTIME_TIMESTAMP=str(t * 10**6),
            MESSAGE="[2023-12-15T18:53:13.009] select/cons_tres: lab_choose: lab-placement job=51262 node=gpub "
            + body,
        )
    )


class Reasons(unittest.TestCase):
    def test_fragmentation_missing_stale_and_whole(self):
        state = dict(configured_gres=[4, 32])
        metrics = dict(
            timestamp=NOW,
            telemetry_healthy=True,
            gpus=[
                dict(allocation_verified=True, colocate=dict(free_shards=n, max_shards=8))
                for n in (0, 2, 1, 1)
            ],
        )
        job = dict(J, colocate=dict(req_shards=4))

        def check():
            return w.capacity(job, "gpua", state, metrics, NOW)

        self.assertIn("单卡最多余 2 片", check()[1])
        job["colocate"] = dict(req_gpu=1)
        self.assertEqual(check()[0], "whole_busy")
        metrics["timestamp"] = NOW - 100
        self.assertIsNone(check())
        metrics["timestamp"] = NOW
        metrics["gpus"][2]["allocation_verified"] = False
        self.assertIsNone(check())
        metrics["gpus"].pop()
        self.assertIsNone(check())

    def test_whole_note_rejects_recycled_id(self):
        job = dict(J, colocate=dict(req_gpu=1))
        submitted = int(w.datetime.datetime.fromisoformat(job["submitted"]).timestamp())
        entry = dict(id=job["id"], submitted=submitted, phase=1, physical=0)
        self.assertIn("优先合并", w.whole_note(job, {"gpub":entry}))
        entry["phase"] = 2
        self.assertIn("GPU 0", w.whole_note(job, {"gpub":entry}))
        entry["retry_until"] = NOW+120
        self.assertIn("失败重试预留至", w.whole_note(job, {"gpub":entry}, NOW))
        self.assertNotIn("失败重试预留至", w.whole_note(job, {"gpub":entry}, NOW+120))
        multi = dict(job, colocate=dict(req_gpu=2))
        group = dict(entry, devices=[3, 0])
        self.assertIn("GPU 0、3", w.whole_note(multi, {"gpub":{"others":[group]}}, NOW))
        self.assertIsNone(w.whole_note(job, {"gpub":group}, NOW))
        entry["submitted"] -= 1
        self.assertIsNone(w.whole_note(job, {"gpub":entry}))

    def test_shard_reservation_is_bound_to_submission_and_width(self):
        job = dict(J, colocate=dict(req_shards=4))
        submitted = int(w.datetime.datetime.fromisoformat(job["submitted"]).timestamp())
        entry = dict(node='gpub', width=4, submitted=submitted, physical=2)
        self.assertIn("预留 4 片", w.shard_note(job, {job["id"]:entry}))
        multi = dict(entry, width=2, indices=[1,0], devices=[0,3])
        self.assertIn("GPU 0、3，每卡 2 片", w.shard_note(
            dict(job, share_count=2), {job["id"]:multi}))
        self.assertIsNone(w.shard_note(job, {job["id"]:multi}))
        self.assertIsNone(w.shard_note(job, {job["id"]:dict(entry,width=3)}))
        self.assertIsNone(w.shard_note(job, {job["id"]:dict(entry,submitted=submitted-1)}))

    def test_pd_both_controllers(self):
        with tempfile.TemporaryDirectory() as t, patch.object(w, "PRIVATE", Path(t)):
            for name, trace, age in [
                ("gpua", TRACE, 4),
                ("gpub", "reject=ram_admission", 20),
            ]:
                packet = dict(ts=NOW, items=dict(_placement=w.parse(event(trace, NOW - age), NOW)))
                Path(t, name + ".json").write_text(json.dumps(packet))
            cell = w.cells([J], {}, NOW)["51262"]
            self.assertIn("等待同卡共享条件", cell)
            self.assertIn("GPU 0、2", cell)
            self.assertIn("GPU 1、3", cell)
            self.assertIn("wait-51262", cell)
            self.assertNotIn("trio_unproven", cell)
            self.assertIn("等待可用资源", w.cells([J], {}, NOW + 110)["51262"])

    def test_latest_candidate_clears_past_rejection(self):
        self.assertEqual(w.parse(event("prior_skipped=10 " + TRACE), NOW), w.parse(event(TRACE), NOW))
        positive = "candidate=0 sample=15 slots= 0/0:score=999,free=0.7"
        self.assertEqual(w.parse(event(positive) + "\n" + event(TRACE, NOW - 1), NOW)[0][-1], [])
        self.assertFalse(w.parse(event(TRACE, NOW - 120), NOW))

    def test_discard_untrusted_or_malformed_text(self):
        records = w.parse("invalid\n" + event("candidate=-1 sample=2 slots= 0/0:<script>"), NOW)
        self.assertEqual(records[0][-1], [])
        self.assertEqual(w.parse(event(TRACE).replace("select/cons_tres:", "wrong:"), NOW), [])
        self.assertNotIn("<script>", str(w.explanation(dict(J, reason="<script>"), {}, {})))
        self.assertEqual(w.cells([dict(J, state="R")], {}, NOW), {})

    def test_one_reason_across_slurm_formats(self):
        raw = "Nodes required for job are DOWN, DRAINED or reserved for jobs in higher priority partitions"
        for text in [raw, raw.replace("DRAINED", "DRAINED, REBOOTING")]:
            for value in [text, f"({text})", "Reason=" + text.replace(" ", "_"),
                          text.replace(" ", "_"), text.replace(" ", "  ")]:
                self.assertEqual(normalize(value), "NodeResources")
                self.assertEqual(normalize(normalize(value)), "NodeResources")
                self.assertIn(normalize(value), RESOURCE_REASONS)
                self.assertIn("目标节点", w.explanation(dict(J, reason=value), {}, {})[0])
        for value in ["Dependency", "JobHeldUser", "ReqNodeNotAvail, Reserved for maintenance",
                      raw + " unrelated", "Reservation", "BeginTime"]:
            self.assertNotIn(normalize(value), RESOURCE_REASONS)

    def test_native_priority_and_lost_telemetry(self):
        history = {("51262", "gpub"): (NOW, [(0, "card_limit")])}
        self.assertIn("优先级", w.explanation(dict(J, reason="(Priority)"), history, {})[0])
        self.assertIn("上限", w.explanation(J, history, {})[0])
        self.assertIn("复用本账号", w.explanation(J, history, {})[1][0])
        self.assertIn("前置", w.explanation(dict(J, reason="Dependency"), {}, {})[0])
        self.assertIn(
            "等待可用资源", w.explanation(dict(J, submitted="2099-01-01T00:00:00"), history, {})[0]
        )
        self.assertIn("节点恢复", w.explanation(J, {}, {"gpub": dict(state="drng")})[0])
        self.assertIn("CPU", w.explanation(J, {}, {"gpub": dict(cpus="48/0/0/48")})[0])
        reason = "(Nodes required for job are DOWN, DRAINED or reserved for jobs in higher priority partitions)"
        self.assertIn("目标节点", w.explanation(dict(J, reason=reason), {}, {})[0])
        self.assertIn("目标节点", w.explanation(dict(J, reason=reason.replace(" ", "_")), {}, {})[0])

    def test_partial_does_not_explain_every_node(self):
        history = {("51262", "gpub"): (NOW, [(2, "vram")])}
        title, lines = w.explanation(dict(J, partition="pro6000,rtx5090", req_node=""), history, {})
        self.assertIn("等待可用资源", title)
        self.assertIn("仅列出", lines[-1])
        self.assertIn("显存", lines[0])


if __name__ == "__main__":
    unittest.main()
