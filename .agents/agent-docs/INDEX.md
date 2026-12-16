---
title: D/F/B/S 文档总索引
author: sync_documents.py
generated: true
---

# D/F/B/S 文档总索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [application](#module-application) |
| [channel_manager](#module-channel_manager) |
| [channel_manager/im_platforms/wechat](#module-channel_manager-im_platforms-wechat) |
| [channel_manager/protocol/acp](#module-channel_manager-protocol-acp) |
| [channel_manager/protocol/ag_ui](#module-channel_manager-protocol-ag_ui) |
| [channel_manager/web](#module-channel_manager-web) |
| [cron](#module-cron) |
| [enterprise](#module-enterprise) |
| [enterprise/user_plane_auth](#module-enterprise-user_plane_auth) |
| [extensions](#module-extensions) |
| [extensions/agentos](#module-extensions-agentos) |
| [extensions/runtime_management_extension](#module-extensions-runtime_management_extension) |
| [extensions_v2](#module-extensions_v2) |
| [message_handler](#module-message_handler) |
| [routing](#module-routing) |
| [scripts/gateway_perf](#module-scripts-gateway_perf) |
| [southbound](#module-southbound) |
| [southbound/data](#module-southbound-data) |
| [southbound/orchestration](#module-southbound-orchestration) |
| [未分类](#module-unclassified) |

<a id="module-application"></a>

## application

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261210-1341-agentos-auth-revocation](designs/active/D-20261210-1341-agentos-auth-revocation/design.md) | D | AgentOS 账户吊销订阅设计方案 | yechenzhen | — |
| [F_20261208_1020_remove_message_forward_wrapper](features/F_20261208_1020_remove_message_forward_wrapper.md) | F | 移除冗余消息转发包装器 | Yoggaboomin | 无独立 D：本次仅移除生产路径未使用的私有包装器，无行为或契约变化。 |
| [F_20261210_1525_unify_inbound_model_auth_preprocessing](features/F_20261210_1525_unify_inbound_model_auth_preprocessing.md) | F | 收敛入站消息 E2A_MODEL_AUTH_PARAM_KEY 剥离与预处理器成员结构 | mingo007 | 无独立 D：局部重构入站归一化与 MessagePreprocessor 成员结构，保持外部协议与 CredentialAccess 注入契约不变。 |

<a id="module-channel_manager"></a>

## channel_manager

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) | D | 企业版用户面认证与准入收进 Gateway 设计方案 | yechenzhen | — |
| [D-20261210-0927-gateway-forwarding-perf](designs/active/D-20261210-0927-gateway-forwarding-perf/design.md) | D | Gateway 转发性能基线设计 | Yoggaboomin | — |
| [D-20261210-1341-agentos-auth-revocation](designs/active/D-20261210-1341-agentos-auth-revocation/design.md) | D | AgentOS 账户吊销订阅设计方案 | yechenzhen | — |
| [B_20261208_2134_enterprise-models-catalog](bugfix/channel_manager/B_20261208_2134_enterprise-models-catalog.md) | B | 企业版 web models.list 下发幽灵模型条目 | zmingh | 无独立 D：无独立 D，方案取舍浓缩于修复与遗留节；服务端另一半修复见 jiuwenswarm 仓 B_20261208_2127。 |

<a id="module-channel_manager-im_platforms-wechat"></a>

## channel_manager/im_platforms/wechat

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0953_execution-completion-marker](bugfix/message_handler/B_20261203_0953_execution-completion-marker.md) | B | 携带执行标识的结束标记被发布为空 chat.final | 刘瑜 | 无独立 D：补齐既有内部结束标记的执行标识兼容，不新增事件或改变业务事件语义。 |

<a id="module-channel_manager-protocol-acp"></a>

## channel_manager/protocol/acp

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261211_1715_gateway_message_normalize_event](features/F_20261211_1715_gateway_message_normalize_event.md) | F | Gateway 消息规范化事件边界纵切 | GuoRen868 | 无独立 D：从既有 13 事件边界候选中抽取单个事件纵切，未单独建立设计文档；事件契约与运行时约束以 business_models.py / business_runtime.py 为准。 |

<a id="module-channel_manager-protocol-ag_ui"></a>

## channel_manager/protocol/ag_ui

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261207_1141_ag_ui_default_access](features/F_20261207_1141_ag_ui_default_access.md) | F | AG-UI 默认启用与开放跨域访问 | Yukuan Jia | 无独立 D：本次是现有 AG-UI 入口默认行为的小范围修正，没有独立设计文档。 |
| [F_20261211_1715_gateway_message_normalize_event](features/F_20261211_1715_gateway_message_normalize_event.md) | F | Gateway 消息规范化事件边界纵切 | GuoRen868 | 无独立 D：从既有 13 事件边界候选中抽取单个事件纵切，未单独建立设计文档；事件契约与运行时约束以 business_models.py / business_runtime.py 为准。 |
| [B_20261207_2050_keepalive_before_acceptance](bugfix/ag_ui/B_20261207_2050_keepalive_before_acceptance.md) | B | AG-UI 受理确认前心跳被误判为业务事件 | Yukuan Jia | 无独立 D：单模块协议流过滤缺陷修复，不改变 AG-UI 公共请求或事件契约。 |
| [S_01_http_ingress](specs/ag_ui/S_01_http_ingress.md) | S | AG-UI HTTP 入口规约 | Yukuan Jia | — |

<a id="module-channel_manager-web"></a>

## channel_manager/web

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0931_agentos_workspace_affinity](features/F_20261204_0931_agentos_workspace_affinity.md) | F | 一体机 Gateway 按 workspace 接入和排程 | Yoggaboomin | 无独立 D：依据用户提供的一体机 VIP 引导方案和已确认的固定 workspace 归属约束，设计文件不在本仓。 |
| [F_20261205_1754_enterprise_user_plane_auth](features/F_20261205_1754_enterprise_user_plane_auth.md) | F | 企业版用户面认证与准入收进 Gateway | yechenzhen | [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) |
| [B_20261202_1401_standalone-enable-result](bugfix/extensions_v2/B_20261202_1401_standalone-enable-result.md) | B | 独立 Gateway 扩展重新启用的加载回执 | Song Haoran | 无独立 D：修复既有启用操作的回执与实际激活语义。 |
| [B_20261203_0953_execution-completion-marker](bugfix/message_handler/B_20261203_0953_execution-completion-marker.md) | B | 携带执行标识的结束标记被发布为空 chat.final | 刘瑜 | 无独立 D：补齐既有内部结束标记的执行标识兼容，不新增事件或改变业务事件语义。 |
| [B_20261207_1444_team-pause-stream-scope](bugfix/message_handler/B_20261207_1444_team-pause-stream-scope.md) | B | 团队暂停被拒或回包迟到时误撤接收流 | Yoggaboomin | 无独立 D：按任务中已确认的修复方案落实，沿用现有暂停事件与协议。 |
| [B_20261208_0918_welink-bindings-edition-check-at-import](bugfix/channel_manager/web/B_20261208_0918_welink-bindings-edition-check-at-import.md) | B | WeLink 本地接口在并行单测中偶发被判为企业版而拒绝 | yechenzhen | 无独立 D：单模块的测试隔离缺陷修复，WeLink 本地接口的企业版判定规则没有变化，无独立设计。 |
| [B_20261209_1436_enterprise_export_download](bugfix/channel_manager/B_20261209_1436_enterprise_export_download.md) | B | 企业版资产导出下载 400/502，且 HTTP 北向仅企业版挂载 | whds5279 | 无独立 D：企业平面 download 按 token/url 分流，缺路由三元组改为 400，资产 HTTP 北向只在企业版挂载。 |
| [B_20261216_0909_web-socket-burst](bugfix/channel_manager/web/B_20261216_0909_web-socket-burst.md) | B | 并发流式输出挤满 WebSocket 出站队列时丢失正文与终态 | 羿寒 王 | 无独立 D：复用每连接有界队列和独立发送协程，沿用现有事件格式与会话重连机制。 |
| [S_01_user_plane_auth](specs/enterprise/S_01_user_plane_auth.md) | S | 企业版用户面认证与准入规约 | yechenzhen | — |

<a id="module-cron"></a>

## cron

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261204_0931_agentos_workspace_affinity](features/F_20261204_0931_agentos_workspace_affinity.md) | F | 一体机 Gateway 按 workspace 接入和排程 | Yoggaboomin | 无独立 D：依据用户提供的一体机 VIP 引导方案和已确认的固定 workspace 归属约束，设计文件不在本仓。 |
| [B_20261204_1115_etcd_watch_reload_retry](bugfix/cron/B_20261204_1115_etcd_watch_reload_retry.md) | B | 恢复 etcd 定时任务监听的重载重试 | Yoggaboomin | 无独立 D：恢复此前的监听重试行为，沿用 etcd 存储已有的退避机制。 |
| [B_20261204_1517_workspace_result_push_retry](bugfix/cron/B_20261204_1517_workspace_result_push_retry.md) | B | workspace 归属查询失败后重试推送定时任务结果 | Yoggaboomin | 无独立 D：修复既有 workspace 归属过滤中的漏推，沿用当前调度队列，无独立设计。 |
| [S_01_workspace_placement](specs/agentos/S_01_workspace_placement.md) | S | 一体机 workspace 归属规约 | Yoggaboomin | — |

<a id="module-enterprise"></a>

## enterprise

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) | D | 企业版用户面认证与准入收进 Gateway 设计方案 | yechenzhen | — |
| [F_20261205_1754_enterprise_user_plane_auth](features/F_20261205_1754_enterprise_user_plane_auth.md) | F | 企业版用户面认证与准入收进 Gateway | yechenzhen | [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) |
| [S_01_user_plane_auth](specs/enterprise/S_01_user_plane_auth.md) | S | 企业版用户面认证与准入规约 | yechenzhen | — |

<a id="module-enterprise-user_plane_auth"></a>

## enterprise/user_plane_auth

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261209_1710_user-plane-no-organization-admission](bugfix/enterprise/user_plane_auth/B_20261209_1710_user-plane-no-organization-admission.md) | B | 不属于任何组织的用户被 Gateway 的组织归属核对拒绝 | yechenzhen | [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) |

<a id="module-extensions"></a>

## extensions

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) | D | 企业版用户面认证与准入收进 Gateway 设计方案 | yechenzhen | — |

<a id="module-extensions-agentos"></a>

## extensions/agentos

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261210-1341-agentos-auth-revocation](designs/active/D-20261210-1341-agentos-auth-revocation/design.md) | D | AgentOS 账户吊销订阅设计方案 | yechenzhen | — |
| [F_20261204_0931_agentos_workspace_affinity](features/F_20261204_0931_agentos_workspace_affinity.md) | F | 一体机 Gateway 按 workspace 接入和排程 | Yoggaboomin | 无独立 D：依据用户提供的一体机 VIP 引导方案和已确认的固定 workspace 归属约束，设计文件不在本仓。 |
| [F_20261210_1341_agentos_auth_revocation_subscription](features/F_20261210_1341_agentos_auth_revocation_subscription.md) | F | AgentOS 账户吊销订阅实施与决策归档 | yechenzhen | [D-20261210-1341-agentos-auth-revocation](designs/active/D-20261210-1341-agentos-auth-revocation/design.md) |
| [S_01_workspace_placement](specs/agentos/S_01_workspace_placement.md) | S | 一体机 workspace 归属规约 | Yoggaboomin | — |
| [S_02_auth_revocation_subscription](specs/agentos/S_02_auth_revocation_subscription.md) | S | AgentOS 账户吊销订阅规约 | yechenzhen | — |

<a id="module-extensions-runtime_management_extension"></a>

## extensions/runtime_management_extension

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261205_1754_enterprise_user_plane_auth](features/F_20261205_1754_enterprise_user_plane_auth.md) | F | 企业版用户面认证与准入收进 Gateway | yechenzhen | [D-20261205-1646-enterprise-user-plane-auth](designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) |
| [S_01_user_plane_auth](specs/enterprise/S_01_user_plane_auth.md) | S | 企业版用户面认证与准入规约 | yechenzhen | — |

<a id="module-extensions_v2"></a>

## extensions_v2

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261211_1715_gateway_message_normalize_event](features/F_20261211_1715_gateway_message_normalize_event.md) | F | Gateway 消息规范化事件边界纵切 | GuoRen868 | 无独立 D：从既有 13 事件边界候选中抽取单个事件纵切，未单独建立设计文档；事件契约与运行时约束以 business_models.py / business_runtime.py 为准。 |
| [B_20261202_1401_standalone-enable-result](bugfix/extensions_v2/B_20261202_1401_standalone-enable-result.md) | B | 独立 Gateway 扩展重新启用的加载回执 | Song Haoran | 无独立 D：修复既有启用操作的回执与实际激活语义。 |

<a id="module-message_handler"></a>

## message_handler

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261210-0927-gateway-forwarding-perf](designs/active/D-20261210-0927-gateway-forwarding-perf/design.md) | D | Gateway 转发性能基线设计 | Yoggaboomin | — |
| [F_20261211_1715_gateway_message_normalize_event](features/F_20261211_1715_gateway_message_normalize_event.md) | F | Gateway 消息规范化事件边界纵切 | GuoRen868 | 无独立 D：从既有 13 事件边界候选中抽取单个事件纵切，未单独建立设计文档；事件契约与运行时约束以 business_models.py / business_runtime.py 为准。 |
| [B_20261203_0953_execution-completion-marker](bugfix/message_handler/B_20261203_0953_execution-completion-marker.md) | B | 携带执行标识的结束标记被发布为空 chat.final | 刘瑜 | 无独立 D：补齐既有内部结束标记的执行标识兼容，不新增事件或改变业务事件语义。 |
| [B_20261207_1444_team-pause-stream-scope](bugfix/message_handler/B_20261207_1444_team-pause-stream-scope.md) | B | 团队暂停被拒或回包迟到时误撤接收流 | Yoggaboomin | 无独立 D：按任务中已确认的修复方案落实，沿用现有暂停事件与协议。 |

<a id="module-routing"></a>

## routing

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261210-0927-gateway-forwarding-perf](designs/active/D-20261210-0927-gateway-forwarding-perf/design.md) | D | Gateway 转发性能基线设计 | Yoggaboomin | — |
| [D-20261210-1341-agentos-auth-revocation](designs/active/D-20261210-1341-agentos-auth-revocation/design.md) | D | AgentOS 账户吊销订阅设计方案 | yechenzhen | — |
| [F_20261204_0931_agentos_workspace_affinity](features/F_20261204_0931_agentos_workspace_affinity.md) | F | 一体机 Gateway 按 workspace 接入和排程 | Yoggaboomin | 无独立 D：依据用户提供的一体机 VIP 引导方案和已确认的固定 workspace 归属约束，设计文件不在本仓。 |
| [B_20261216_0909_web-socket-burst](bugfix/channel_manager/web/B_20261216_0909_web-socket-burst.md) | B | 并发流式输出挤满 WebSocket 出站队列时丢失正文与终态 | 羿寒 王 | 无独立 D：复用每连接有界队列和独立发送协程，沿用现有事件格式与会话重连机制。 |

<a id="module-scripts-gateway_perf"></a>

## scripts/gateway_perf

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_20261210_1117_gateway_forwarding_perf](features/F_20261210_1117_gateway_forwarding_perf.md) | F | Gateway 转发压测工具实施记录 | Yoggaboomin | [D-20261210-0927-gateway-forwarding-perf](designs/active/D-20261210-0927-gateway-forwarding-perf/design.md) |

<a id="module-southbound"></a>

## southbound

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261210-0927-gateway-forwarding-perf](designs/active/D-20261210-0927-gateway-forwarding-perf/design.md) | D | Gateway 转发性能基线设计 | Yoggaboomin | — |

<a id="module-southbound-data"></a>

## southbound/data

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261209_1436_enterprise_export_download](bugfix/channel_manager/B_20261209_1436_enterprise_export_download.md) | B | 企业版资产导出下载 400/502，且 HTTP 北向仅企业版挂载 | whds5279 | 无独立 D：企业平面 download 按 token/url 分流，缺路由三元组改为 400，资产 HTTP 北向只在企业版挂载。 |

<a id="module-southbound-orchestration"></a>

## southbound/orchestration

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [D-20261204-1625-agentos-instance-admission](designs/active/D-20261204-1625-agentos-instance-admission/design.md) | D | AgentOS 单节点实例上限生命周期准入设计方案 | ruiqiang2 | — |
| [F_20261204_1705_agentos-instance-admission](features/F_20261204_1705_agentos-instance-admission.md) | F | AgentOS 单节点实例生命周期准入 | ruiqiang2 | [D-20261204-1625-agentos-instance-admission](designs/active/D-20261204-1625-agentos-instance-admission/design.md) |
| [S_01_agentos-instance-admission](specs/southbound/S_01_agentos-instance-admission.md) | S | AgentOS 实例创建准入规约 | ruiqiang2 | — |

<a id="module-unclassified"></a>

## 未分类

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [README](designs/README.md) | D | 设计资产 | 待确认 | — |
| [REGISTRY](designs/REGISTRY.md) | D | 历史设计编号台账（REGISTRY） | 待确认 | — |
