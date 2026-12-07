# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 逐站复接回执

黑名单按单位解除后，接收端按站点恢复接单。限制按（单位, 站点）登记，解除以原限制编号为幂等键签发逐站复接回执；解除决定送往路由端途中掉线时，恢复连接后重提解除/领取/更正均返回首次办理的结果。回执绑定站点，他站不得借用；复接被更正（如补证归错站点）后，已合法领取的任务保留领办事实并交值班席移交，仅看过候选路由的站点不得再领取。

```sh
# 登记站点限制（同一单位各站分别受限）
curl -X POST http://127.0.0.1:8000/api/business/restrictions -H 'Content-Type: application/json' -d '{"unit":"恒安电梯维保公司","station":"东站","reason":"补证材料待核"}'
# 凭原限制编号解除并签发复接回执（重提返回同一回执）
curl -X POST http://127.0.0.1:8000/api/business/reinstate/lift -H 'Content-Type: application/json' -d '{"restriction_no":"REST-..."}'
# 值班员凭原限制编号确认站点能否实领工单
curl http://127.0.0.1:8000/api/business/reinstate/REST-...
# 路由端确认收到解除决定；更正回执（补证归错站点）
curl -X POST http://127.0.0.1:8000/api/business/reinstate/receipts/RCP-.../confirm
curl -X POST http://127.0.0.1:8000/api/business/reinstate/correct -H 'Content-Type: application/json' -d '{"receipt_no":"RCP-...","reason":"补证归错站点"}'
# 按候选路由派发、站点领取（记录领取当时所用的资格）
curl -X POST http://127.0.0.1:8000/api/business/station-dispatch -H 'Content-Type: application/json' -d '{"task_type":"故障报修","task_ref":"R-1","message":"派发","stations":[{"unit":"恒安电梯维保公司","station":"北站"},{"unit":"恒安电梯维保公司","station":"东站"}]}'
curl -X POST http://127.0.0.1:8000/api/business/station-claim -H 'Content-Type: application/json' -d '{"task_id":"TASK-...","unit":"恒安电梯维保公司","station":"东站","receipt_no":"RCP-..."}'
# 值班席移交清单与办理；从原任务查实际持有人、领取资格与移交责任
curl 'http://127.0.0.1:8000/api/business/transfers?status=待移交'
curl -X POST http://127.0.0.1:8000/api/business/tasks/TASK-.../transfer -H 'Content-Type: application/json' -d '{"to_unit":"恒安电梯维保公司","to_station":"北站","operator":"值班员"}'
curl http://127.0.0.1:8000/api/business/tasks/TASK-.../provenance
```
