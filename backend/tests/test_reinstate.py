"""逐站复接回执测试：解除、领取、更正的幂等重提与任务溯源。

场景：同一单位东、西两站分别受限；东站补证复接，解除决定送往路由端时
掉线，恢复连接后重提解除拿到同一张回执。任务一同时到达仍具资格的北站
与刚恢复的东站，东站凭回执合法领取；随后东站复接因补证归错站点被更正，
在办任务保留领办事实并交值班席移交北站。任务二按更正后的资格派发，
仅看过候选路由的东站不得再领取，西站始终不能借东站的回执接单。
"""
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


class ReinstateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = tempfile.mkdtemp()
        os.environ["WORKBENCH_DB"] = str(Path(cls.db_path) / "workbench.sqlite3")
        os.environ["DISPATCH_DB"] = str(Path(cls.db_path) / "dispatch.sqlite3")

        from app.main import app
        cls.client = TestClient(app)

        cls.unit = "恒安电梯维保公司"
        cls.east = {"unit": cls.unit, "station": "东站"}
        cls.west = {"unit": cls.unit, "station": "西站"}
        cls.north = {"unit": cls.unit, "station": "北站"}

    def _dispatch(self, task_ref, stations):
        resp = self.client.post("/api/business/station-dispatch", json={
            "task_type": "故障报修",
            "task_ref": task_ref,
            "message": f"逐站复接测试 {task_ref}",
            "stations": stations,
            "priority": 1,
        })
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_01_register_restrictions_per_station(self):
        # 同一单位东、西两站分别受限
        resp = self.client.post("/api/business/restrictions", json={
            **self.east, "reason": "补证材料待核",
        })
        self.assertEqual(resp.status_code, 200)
        self.__class__.rest_east = resp.json()["restriction_no"]
        self.assertTrue(self.rest_east.startswith("REST-"))

        resp = self.client.post("/api/business/restrictions", json={
            **self.west, "reason": "年检不合格",
        })
        self.__class__.rest_west = resp.json()["restriction_no"]
        self.assertNotEqual(self.rest_east, self.rest_west)

        # 生效中的限制重复登记返回原编号
        resp = self.client.post("/api/business/restrictions", json={
            **self.east, "reason": "重复登记",
        })
        self.assertEqual(resp.json()["restriction_no"], self.rest_east)

        # 值班员查询：未解除前东、西站均不能实领工单
        for rest in (self.rest_east, self.rest_west):
            resp = self.client.get(f"/api/business/reinstate/{rest}")
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["can_claim"])

    def test_02_lift_east_restriction_with_replay(self):
        # 东站补证复接：解除决定首次办理
        resp = self.client.post("/api/business/reinstate/lift",
                                json={"restriction_no": self.rest_east})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["replayed"])
        self.__class__.receipt_east = data["receipt"]["receipt_no"]
        self.assertEqual(data["receipt"]["station"], "东站")
        self.assertEqual(data["receipt"]["delivery"], "待送达")

        # 解除决定送往路由端时掉线，恢复连接后重提解除 → 同一张回执
        resp = self.client.post("/api/business/reinstate/lift",
                                json={"restriction_no": self.rest_east})
        data = resp.json()
        self.assertTrue(data["replayed"])
        self.assertEqual(data["receipt"]["receipt_no"], self.receipt_east)

        # 路由端确认收到解除决定
        resp = self.client.post(
            f"/api/business/reinstate/receipts/{self.receipt_east}/confirm")
        self.assertEqual(resp.json()["delivery"], "已送达")

        # 值班员凭原限制编号确认：东站能实领工单，西站不能
        resp = self.client.get(f"/api/business/reinstate/{self.rest_east}")
        data = resp.json()
        self.assertTrue(data["can_claim"])
        self.assertEqual(data["qualification"], self.receipt_east)
        resp = self.client.get(f"/api/business/reinstate/{self.rest_west}")
        self.assertFalse(resp.json()["can_claim"])

    def test_03_task_arrives_at_north_and_east(self):
        # 任务一同时到达仍具资格的北站和刚恢复的东站
        data = self._dispatch("REINSTATE-001", [self.north, self.east])
        self.__class__.task1 = data["task_id"]
        eligible = {s["station"] for s in data["eligible_stations"]}
        self.assertEqual(eligible, {"北站", "东站"})

        # 两站先后查看候选路由
        for station in (self.north, self.east):
            resp = self.client.get(
                f"/api/business/tasks/{self.task1}/candidates",
                params=station)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.json()["candidates"]), 2)

        # 东站凭回执合法领取，资格快照为回执编号
        resp = self.client.post("/api/business/station-claim", json={
            **self.east, "task_id": self.task1, "worker": "班组甲",
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["qualification"], self.receipt_east)
        self.__class__.task1_east_token = data["token"]

        # 唯一实际持有人：北站再领取被拒
        resp = self.client.post("/api/business/station-claim", json={
            **self.north, "task_id": self.task1,
        })
        self.assertEqual(resp.status_code, 409)

    def test_04_west_cannot_borrow_east_receipt(self):
        # 西站是候选站点，但始终不能借东站的回执接单
        data = self._dispatch("REINSTATE-002", [self.west, self.north])
        self.__class__.task_west = data["task_id"]
        eligible = {s["station"] for s in data["eligible_stations"]}
        self.assertEqual(eligible, {"北站"})

        resp = self.client.post("/api/business/station-claim", json={
            **self.west, "task_id": self.task_west,
            "receipt_no": self.receipt_east,
        })
        self.assertEqual(resp.status_code, 409)
        self.assertIn("不得借用", resp.json()["detail"])

    def test_05_correct_east_receipt(self):
        # 东站复接因补证归错站点受到更正
        resp = self.client.post("/api/business/reinstate/correct", json={
            "receipt_no": self.receipt_east, "reason": "补证归错站点",
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertFalse(data["replayed"])
        self.assertEqual(data["status"], "已更正")
        self.assertEqual(data["restriction_status"], "生效")
        self.assertEqual(data["transfers"], [self.task1])

        # 已合法领取的保留真实领办事实，交值班席办理移交
        resp = self.client.get("/api/business/tasks",
                               params={"status": "claimed"})
        task1 = next(t for t in resp.json() if t["task_id"] == self.task1)
        self.assertEqual(task1["station"], "东站")
        self.assertEqual(task1["qualification"], self.receipt_east)
        self.assertEqual(task1["transfer_status"], "待移交")
        self.assertEqual(task1["transfer_to"], "值班席")

        # 更正后东站不能实领工单
        resp = self.client.get(f"/api/business/reinstate/{self.rest_east}")
        self.assertFalse(resp.json()["can_claim"])

        # 恢复连接后重提更正 → 首次办理结果，不重复移交
        resp = self.client.post("/api/business/reinstate/correct", json={
            "receipt_no": self.receipt_east, "reason": "补证归错站点",
        })
        data = resp.json()
        self.assertTrue(data["replayed"])
        self.assertEqual(data["transfers"], [self.task1])

    def test_06_second_task_dispatched_by_corrected_qualification(self):
        # 任务二按更正后的资格派发：东站不再具备资格
        data = self._dispatch("REINSTATE-003", [self.north, self.east])
        self.__class__.task2 = data["task_id"]
        eligible = {s["station"] for s in data["eligible_stations"]}
        self.assertEqual(eligible, {"北站"})
        ineligible = {s["station"] for s in data["ineligible_stations"]}
        self.assertEqual(ineligible, {"东站"})

        # 东站只看过候选路由、尚未取得租约，不得再领取
        self.client.get(f"/api/business/tasks/{self.task2}/candidates",
                        params=self.east)
        resp = self.client.post("/api/business/station-claim", json={
            **self.east, "task_id": self.task2,
        })
        self.assertEqual(resp.status_code, 409)

        # 北站领取任务二；恢复连接后重提领取 → 原租约令牌
        resp = self.client.post("/api/business/station-claim", json={
            **self.north, "task_id": self.task2, "worker": "班组乙",
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["qualification"], "未受限")
        resp = self.client.post("/api/business/station-claim", json={
            **self.north, "task_id": self.task2, "worker": "班组乙",
        })
        self.assertTrue(resp.json()["replayed"])
        self.assertEqual(resp.json()["token"], data["token"])

    def test_07_duty_desk_transfers_task1(self):
        # 值班席办理移交：任务一移交给仍具资格的北站
        resp = self.client.get("/api/business/transfers",
                               params={"status": "待移交"})
        self.assertEqual([t["task_id"] for t in resp.json()], [self.task1])

        resp = self.client.post(f"/api/business/tasks/{self.task1}/transfer",
                                json={**{"to_unit": self.unit,
                                         "to_station": "北站",
                                         "operator": "值班员王五"}})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["holder"]["station"], "北站")
        self.assertEqual(data["qualification"], "未受限")
        self.__class__.task1_north_token = data["token"]

        # 移交给不具备资格的站点（东站）会被拒绝——先造一笔待移交再验证
        # 此处直接验证移交清单已清空待移交
        resp = self.client.get("/api/business/transfers",
                               params={"status": "待移交"})
        self.assertEqual(resp.json(), [])

    def test_08_provenance_from_original_task(self):
        # 从原任务查回唯一实际持有人、领取当时所用的资格和后续移交责任
        resp = self.client.get(f"/api/business/tasks/{self.task1}/provenance")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["holder"]["station"], "北站")
        self.assertEqual(data["qualification"], "未受限")
        self.assertEqual(data["transfer"]["status"], "已移交")
        self.assertEqual(data["transfer"]["responsible"], "值班席")
        self.assertEqual(data["transfer"]["reason"], "补证归错站点")

        # 真实领办事实：东站曾凭复接回执合法领取
        self.assertEqual(len(data["history"]), 1)
        past = data["history"][0]
        self.assertEqual(past["station"], "东站")
        self.assertEqual(past["qualification"], self.receipt_east)
        self.assertEqual(past["release_reason"], "补证归错站点")

        # 候选路由查看记录：北、东两站都看过
        viewers = {v["station"] for v in data["route_views"]}
        self.assertEqual(viewers, {"北站", "东站"})

    def test_09_transferred_task_ack_with_new_token(self):
        # 移交后的新租约可经既有回执端点完成
        resp = self.client.post("/api/business/ack", json={
            "token": self.task1_north_token,
            "result": "已完成",
            "summary": "北站接手后完成",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])

        # 东站旧令牌已随移交作废，不能再回执
        resp = self.client.post("/api/business/ack", json={
            "token": self.task1_east_token, "result": "已完成",
        })
        self.assertEqual(resp.status_code, 404)

    def test_10_west_remains_restricted_throughout(self):
        # 更正之后西站仍受限，借回执或直接领取都被拒
        data = self._dispatch("REINSTATE-004", [self.west])
        self.assertEqual(data["eligible_stations"], [])
        resp = self.client.post("/api/business/station-claim", json={
            **self.west, "task_id": data["task_id"],
        })
        self.assertEqual(resp.status_code, 409)
        resp = self.client.post("/api/business/station-claim", json={
            **self.west, "task_id": data["task_id"],
            "receipt_no": self.receipt_east,
        })
        self.assertEqual(resp.status_code, 409)

    def test_11_unknown_numbers_are_404(self):
        resp = self.client.post("/api/business/reinstate/lift",
                                json={"restriction_no": "REST-UNKNOWN"})
        self.assertEqual(resp.status_code, 404)
        resp = self.client.post("/api/business/reinstate/correct", json={
            "receipt_no": "RCP-UNKNOWN", "reason": "测试",
        })
        self.assertEqual(resp.status_code, 404)
        resp = self.client.get("/api/business/tasks/TASK-UNKNOWN/provenance")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
