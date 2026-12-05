# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 目标平台投递委派

投递按“目标平台（target）”隔离，节点必须持有管理员颁发的有效发送许可才能领取与出站。许可按目标与有效期独立委派，同一批次号在不同目标下是相互独立的投递，跨目标不共享许可。

管理员办理入口（`/api/dispatch/delegations`）：

```sh
# 按目标 P8 给节点 W1 委派 600 秒的发送许可（也可用 expires_at 指定到期时刻）
curl -X POST http://127.0.0.1:8000/api/dispatch/delegations \
  -H 'Content-Type: application/json' -d '{"target":"P8","worker":"W1","ttl_seconds":600}'
curl 'http://127.0.0.1:8000/api/dispatch/delegations?target=P8&worker=W1'
# 节点出站前收回委托
curl -X POST http://127.0.0.1:8000/api/dispatch/delegations/1/revoke \
  -H 'Content-Type: application/json' -d '{"reason":"出站前收回"}'
```

领取与出站的权限规则：

- 入队可携带 `target`：`POST /api/dispatch/jobs`，body 形如 `{"reference":"T9","message":"...","target":"P8"}`。
- `POST /api/dispatch/claim` 只派发该节点持有有效委托的目标投递；队列有单但无许可返回 HTTP 403，队列全空返回 409。
- 新增 `POST /api/dispatch/jobs/{id}/send` 表示实际出站：再次校验指定目标发送许可，许可失效则把该单交回队列并登记一条可核对的交回记录（`GET /api/dispatch/handbacks`）；出站成功生成唯一外部回执号，重复出站幂等返回同一回执号。
- 收回委托时，节点尚未出站的领取被交回（结果可在响应与 `/handbacks` 核对），已出站的不受影响，仍可 `ack` 确认原外部回执。
- 已撤权节点对历史单与迟到回执只能读回原结果（幂等），不能恢复已收回的领取资格；被交回的单可由新获委托的节点重新领取，整笔最终只有一个外部确认。
- 未携带 `target` 的投递沿用旧的单队列语义，不做目标许可校验，旧数据库会自动迁移。

