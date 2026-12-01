# 周配菜箱复购入口的模块与故障回归

- 领域：AI/ML - 搜索与推荐
- 生鲜周配增长运营员根据生鲜周配会员的续箱曝光请求生成带稳定分桶及熔断原因的续配入口。

## 功能模块

| 模块 | 操作 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 renewal_policy | 增量登记、发布、回滚并记录当前激活代际 | `POST /releases` | `src/harvestlane/renewal_policy/contracts.py`  `src/harvestlane/renewal_policy/service.py` | `tests/test_renewal_policy.py` |
| M2 renewal_recall | 标题、标记、分面独立召回，按有并列处理的 RRF 合并 | `POST /route-renewal` | `src/harvestlane/renewal_recall/contracts.py` `src/harvestlane/renewal_recall/rank_fusion.py` `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py` |
| M3 cohort_routing | 按实验优先级与稳定主体分桶互斥分流，按期限内曝光失败率熔断 | `POST /route-renewal` | `src/harvestlane/cohort_routing/contracts.py` `src/harvestlane/cohort_routing/allocator.py` `src/harvestlane/cohort_routing/service.py` | `tests/test_cohort_routing.py` |
| M4 box_composition | 逐项校验配包件的有效期、总件数、必备项与禁止项 | `POST /route-renewal` | `src/harvestlane/box_composition/contracts.py` `src/harvestlane/box_composition/kit.py` `src/harvestlane/box_composition/service.py` | `tests/test_box_composition.py` |
| M5 checkout_lane | 按组权重使用最大余数法分配位置，可在类别稀缺时回收容量 | `POST /route-renewal` | `src/harvestlane/checkout_lane/contracts.py` `src/harvestlane/checkout_lane/quota.py` `src/harvestlane/checkout_lane/service.py` | `tests/test_checkout_lane.py` |
| M6 exposure_journal | 记录决定与后续结果，按窗口查阅去重后的观测 | `GET /activity` | `src/harvestlane/exposure_journal/contracts.py`  `src/harvestlane/exposure_journal/service.py` | `tests/test_exposure_journal.py` |
| M7 delivery_schedule | 按配送线路、下单日期和会员条件核算可送日期 | `POST /route-renewal` | `src/harvestlane/delivery_schedule/contracts.py` `src/harvestlane/delivery_schedule/delivery_schedule_rules.py` | `tests/test_delivery_schedule.py` |
| M8 renewal_pagination | 冻结召回骨架逐页浏览，跨页上下文 + 当前可售裁决、配额补足、页面重放与游标代际绑定 | `POST /route-renewal/pages`、`POST /route-renewal`（带 `cursor`）、`renewal-pages` | `src/harvestlane/renewal_recall/pagination.py` `src/harvestlane/box_composition/service.py`（`adjudicate`） `src/harvestlane/flow.py`（`Desk.renewal_pages`） | `tests/test_renewal_pagination.py` |

## 边界回归

| 编号 | 故障 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-23 | 闭区间会重复纳入已经到期的记录 | `src/harvestlane/box_composition/service.py` | `tests/test_box_composition.py::TestVisibility::test_explicit_end_is_exclusive` |
| TRAP-26 | 陈旧激活代际覆盖新变动 | `src/harvestlane/renewal_policy/service.py` | `tests/test_renewal_policy.py::TestCatalog::test_adjacent_versions_compare_epoch` |
| TRAP-41 | 进程重启不能丢失已发布代际 | `src/harvestlane/renewal_policy/service.py` | `tests/test_renewal_policy.py::TestCatalog::test_commit_and_restart` |
| TRAP-42 | 熔断聚合只读取请求前已落账的曝光结果 | `src/harvestlane/cohort_routing/service.py` | `tests/test_cohort_routing.py::TestSignal::test_circuit_ignores_future_outcomes` |
| TRAP-43 | 空查询无候选也有确定结果 | `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py::TestRetrieval::test_empty_request_distinct_from_dirty_row` |
| TRAP-50 | 通道量纲变更不应改变融合排名 | `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py::TestRetrieval::test_fusion_scale_invariance` |
| TRAP-53 | 加入其他候选不改变已存在候选的信号 | `src/harvestlane/cohort_routing/service.py` | `tests/test_cohort_routing.py::TestSignal::test_candidate_invariance_in_mixed_batch` |
| TRAP-54 | 修改字典后下游不复用上一份索引 | `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py::TestRetrieval::test_upstream_dictionary_replacement` |

## 续配逐页召回回归

翻页链以首屏冻结的 RRF 骨架为页间上下文，每页按当前目录重读可售状态；游标落账，重试返回原页，代际与请求上下文绑定。

| 契约条款 | 处理位置 | 测试 |
| --- | --- | --- |
| 首屏按配额出页并签发游标 | `renewal_recall/pagination.py::RenewalPager.first_page` | `tests/test_renewal_pagination.py::TestRenewalPagination::test_first_page_is_quota_sized_and_carries_cursor` |
| 沿冻结骨架逐页、页间不重出、末页结束 | `pagination.py::resolve_page` | `test_walk_follows_frozen_backbone_without_duplicates`、`test_sample_registry_pages_through_sellable_recall` |
| 途中冻结：失效箱不出下一页且配额补足 | `box_composition/service.py::adjudicate` + `resolve_page` | `test_frozen_box_is_removed_and_quota_backfilled` |
| 途中停办（发布撤回）：`REMOVED` 跳过并补足 | `pagination.py::resolve_page` | `test_discontinued_box_removed_by_release_is_backfilled` |
| 有效期到期：`OUTSIDE_VALIDITY` 跳过 | `box_composition/service.py::adjudicate` | `test_expired_window_box_is_skipped_on_later_page` |
| 尾部全部失效：空终页、无游标 | `pagination.py::resolve_page` | `test_invalid_tail_ends_when_no_sellable_candidate_remains` |
| 同页重试返回原结果（目录再变也不变） | `pagination.py::PageBook.get_page_result` | `test_same_page_retry_returns_original_result` |
| 首屏 `request_id` 幂等且代际后重新开 walk | `PageBook.find_first_page` | `test_first_page_request_id_is_idempotent`、`test_first_page_ticket_rebinds_after_generation_change` |
| 代际变化后旧游标失效（严格栅栏） | `pagination.py::assert_generation` / `strict_generation` | `test_strict_cursor_fence_rejects_old_generation` |
| 游标不得跨请求串用 | `pagination.py::context_fingerprint` | `test_cursor_cannot_be_cross_used_with_other_context` |
| 非法/未知游标分别 422/409 | `pagination.py::decode_cursor_token`、`PageBook.get_cursor` | `test_malformed_and_unknown_cursors_are_rejected`、`test_http_cursor_errors_map_to_422_and_409` |
| 账本重启可重放、可续翻 | `pagination.py::PageBook`（WAL SQLite） | `test_walk_and_replay_survive_process_restart`、`test_page_book_is_wal_durable_like_other_ledgers` |
| HTTP 新入口与主入口 `cursor` 分支 | `http_api.py::route_table`、`flow.py::Desk.find` | `test_http_pages_endpoint_and_cursor_retry`、`test_legacy_route_renewal_without_cursor_is_unchanged` |

发布安装同一个版本的索引、信号、限制与排序策略。服务以一次读取获得内容和实时限制，每张回执记录使用的版本与激活代际。
