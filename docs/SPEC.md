# 周配菜箱复购入口接口契约

## 请求与状态

`at`、`starts`、`ends` 使用同一时钟的整数秒，区间包含开始、不包含结束。`region` 与 `roles` 由运营入口提供。`actor` 表示业务主体，`request_id` 是一次决定的幂等键，在同一个激活代际内必须绑定相同请求体。

`records[]` 是登记的完整修订，含 `key`、`revision`、`title`、`body`、有效区间、敏感角色、展示分组、标签、分面和业务属性。删除写入 `remove[]`，元素只需业务键和新修订号。发版、回滚和实时冻结均比较 `expected_epoch`。固定 `version` 标识内容版本，`epoch` 则在激活内容版本或实时冻结变化时前进。

## 决策

- 逐项校验配包件的有效期、总件数、必备项与禁止项。
- 标题、标记、分面独立召回，按有并列处理的 RRF 合并。
- 按实验优先级与稳定主体分桶互斥分流，按期限内曝光失败率熔断。在线得分是候选相关性与信号权重之积。`signals.origins` 声明各信号来源及退化原因计数。
- 按配送线路、下单日期和会员条件核算可送日期。通过的条目在 `operator_check` 证据中附带该场景的计算结果。
- 按组权重使用最大余数法分配位置，可在类别稀缺时回收容量。候选分数必须有限，`selection_metrics` 来自当前可见集合及最终展示条目。

## 返回状态

- `ready` 返回可执行的条目，`no_match` 返回空列表和解释字段。
- 发布回执中的 `rejected` 标识未进入状态的坏行，歧义变更与陈旧输入分别返回 422 与 409。
- 不可见的条目由后台在召回前排除。实时冻结在回滚时继续生效。已提交的决定可以通过原来相同条件重试，当前登记代际变化后使用新状态重新求值。

## 逐页召回（续配翻页）

`POST /route-renewal/pages` 与 `POST /route-renewal` 请求体中的 `cursor` 字段提供逐页召回浏览。首次请求 `cursor` 为空，`limit` 即当页配额（1–30，默认 5）；响应返回 `items`、`keys`、`page`、`page_size`、`has_more` 与 `next_cursor`（同时以 `cursor` 别名回传），末页无候选时 `next_cursor` 为空、`status` 为 `no_match`。

- 首屏在当前激活代际上，按既有 RRF 融合顺序对**当前可售集合**生成冻结的召回骨架（backbone，含顺序与分数），作为整条翻页链的页间上下文。
- 后续页持 `next_cursor` 续取：扫描位置单调向前，每个骨架位置至多扫描一次；每页都用当前目录读取重新裁决可售状态（区域/角色、有效期闭开区间、实时冻结、配包规则、条目是否仍在目录）。冻结或停办（已移除）的箱记入 `page_context.skipped`（`LIVE_HOLD`/`REMOVED`/`OUTSIDE_VALIDITY` 等）且不得出现在该页；失效项移走后继续向后取可售候选补足当页配额。
- 已服务的键跨页不重出；骨架耗尽即结束。翻页途中目录发生回退、停办或冻结时，默认模式不重排骨架、不重置页间上下文，而是按上述当前状态裁决并把下一游标重新锚定到最新代际（响应 `generation_changed=true`），因此不会出现前页箱在下一页重出。
- 同一页请求（同一游标句柄）重试返回首次落账的页面原文（含相同 `items` 与下一游标），即使目录此后变动；页面回执持久化在独立的 `page_book.sqlite3`（WAL），进程重启后仍可重放与续翻。
- 游标是服务端签发的不透明句柄，绑定规范化请求上下文指纹（query、at、region、actor、roles、facets、limit）与签发时代际。上下文不一致返回 409 `CURSOR_REQUEST_MISMATCH`；未知句柄返回 409 `CURSOR_UNKNOWN`；结构非法返回 422 `INVALID_CURSOR`。需要把整条步行钉死在单一目录代际时，可使用 `Desk.renewal_pages(body, strict_generation=True)` / `RenewalPager(..., strict_generation=True)`，代际漂移即返回 409 `CURSOR_GENERATION_EXPIRED`，客户端应从空游标首屏重新开始。

`sample_data/page_request.json` 是翻页请求样本；CLI 对应 `python -m harvestlane renewal-pages <file>`。

## 本地样本

`register.json` 初始化在班记录以及策略，`request.json` 重放生鲜周配会员的续箱曝光请求，`late_changes.json` 同时携带修订、撤回和期限上下界颠倒的坏行。`hold.json` 适合交接时临时冻结备用项。
