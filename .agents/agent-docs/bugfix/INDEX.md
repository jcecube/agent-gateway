---
title: 故障修复 B索引
author: sync_documents.py
generated: true
---

# 故障修复 B索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [channel_manager](#module-channel_manager) |
| [channel_manager/im_platforms/wechat](#module-channel_manager-im_platforms-wechat) |
| [channel_manager/protocol/ag_ui](#module-channel_manager-protocol-ag_ui) |
| [channel_manager/web](#module-channel_manager-web) |
| [cron](#module-cron) |
| [enterprise/user_plane_auth](#module-enterprise-user_plane_auth) |
| [extensions_v2](#module-extensions_v2) |
| [message_handler](#module-message_handler) |
| [routing](#module-routing) |
| [southbound/data](#module-southbound-data) |

<a id="module-channel_manager"></a>

## channel_manager

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261208_2134_enterprise-models-catalog](channel_manager/B_20261208_2134_enterprise-models-catalog.md) | B | 企业版 web models.list 下发幽灵模型条目 | zmingh | 无独立 D：无独立 D，方案取舍浓缩于修复与遗留节；服务端另一半修复见 jiuwenswarm 仓 B_20261208_2127。 |

<a id="module-channel_manager-im_platforms-wechat"></a>

## channel_manager/im_platforms/wechat

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0953_execution-completion-marker](message_handler/B_20261203_0953_execution-completion-marker.md) | B | 携带执行标识的结束标记被发布为空 chat.final | 刘瑜 | 无独立 D：补齐既有内部结束标记的执行标识兼容，不新增事件或改变业务事件语义。 |

<a id="module-channel_manager-protocol-ag_ui"></a>

## channel_manager/protocol/ag_ui

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261207_2050_keepalive_before_acceptance](ag_ui/B_20261207_2050_keepalive_before_acceptance.md) | B | AG-UI 受理确认前心跳被误判为业务事件 | Yukuan Jia | 无独立 D：单模块协议流过滤缺陷修复，不改变 AG-UI 公共请求或事件契约。 |

<a id="module-channel_manager-web"></a>

## channel_manager/web

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261202_1401_standalone-enable-result](extensions_v2/B_20261202_1401_standalone-enable-result.md) | B | 独立 Gateway 扩展重新启用的加载回执 | Song Haoran | 无独立 D：修复既有启用操作的回执与实际激活语义。 |
| [B_20261203_0953_execution-completion-marker](message_handler/B_20261203_0953_execution-completion-marker.md) | B | 携带执行标识的结束标记被发布为空 chat.final | 刘瑜 | 无独立 D：补齐既有内部结束标记的执行标识兼容，不新增事件或改变业务事件语义。 |
| [B_20261207_1444_team-pause-stream-scope](message_handler/B_20261207_1444_team-pause-stream-scope.md) | B | 团队暂停被拒或回包迟到时误撤接收流 | Yoggaboomin | 无独立 D：按任务中已确认的修复方案落实，沿用现有暂停事件与协议。 |
| [B_20261208_0918_welink-bindings-edition-check-at-import](channel_manager/web/B_20261208_0918_welink-bindings-edition-check-at-import.md) | B | WeLink 本地接口在并行单测中偶发被判为企业版而拒绝 | yechenzhen | 无独立 D：单模块的测试隔离缺陷修复，WeLink 本地接口的企业版判定规则没有变化，无独立设计。 |
| [B_20261209_1436_enterprise_export_download](channel_manager/B_20261209_1436_enterprise_export_download.md) | B | 企业版资产导出下载 400/502，且 HTTP 北向仅企业版挂载 | whds5279 | 无独立 D：企业平面 download 按 token/url 分流，缺路由三元组改为 400，资产 HTTP 北向只在企业版挂载。 |
| [B_20261216_0909_web-socket-burst](channel_manager/web/B_20261216_0909_web-socket-burst.md) | B | 并发流式输出挤满 WebSocket 出站队列时丢失正文与终态 | 羿寒 王 | 无独立 D：复用每连接有界队列和独立发送协程，沿用现有事件格式与会话重连机制。 |

<a id="module-cron"></a>

## cron

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261204_1115_etcd_watch_reload_retry](cron/B_20261204_1115_etcd_watch_reload_retry.md) | B | 恢复 etcd 定时任务监听的重载重试 | Yoggaboomin | 无独立 D：恢复此前的监听重试行为，沿用 etcd 存储已有的退避机制。 |
| [B_20261204_1517_workspace_result_push_retry](cron/B_20261204_1517_workspace_result_push_retry.md) | B | workspace 归属查询失败后重试推送定时任务结果 | Yoggaboomin | 无独立 D：修复既有 workspace 归属过滤中的漏推，沿用当前调度队列，无独立设计。 |

<a id="module-enterprise-user_plane_auth"></a>

## enterprise/user_plane_auth

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261209_1710_user-plane-no-organization-admission](enterprise/user_plane_auth/B_20261209_1710_user-plane-no-organization-admission.md) | B | 不属于任何组织的用户被 Gateway 的组织归属核对拒绝 | yechenzhen | [D-20261205-1646-enterprise-user-plane-auth](../designs/active/D-20261205-1646-enterprise-user-plane-auth/design.md) |

<a id="module-extensions_v2"></a>

## extensions_v2

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261202_1401_standalone-enable-result](extensions_v2/B_20261202_1401_standalone-enable-result.md) | B | 独立 Gateway 扩展重新启用的加载回执 | Song Haoran | 无独立 D：修复既有启用操作的回执与实际激活语义。 |

<a id="module-message_handler"></a>

## message_handler

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261203_0953_execution-completion-marker](message_handler/B_20261203_0953_execution-completion-marker.md) | B | 携带执行标识的结束标记被发布为空 chat.final | 刘瑜 | 无独立 D：补齐既有内部结束标记的执行标识兼容，不新增事件或改变业务事件语义。 |
| [B_20261207_1444_team-pause-stream-scope](message_handler/B_20261207_1444_team-pause-stream-scope.md) | B | 团队暂停被拒或回包迟到时误撤接收流 | Yoggaboomin | 无独立 D：按任务中已确认的修复方案落实，沿用现有暂停事件与协议。 |

<a id="module-routing"></a>

## routing

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261216_0909_web-socket-burst](channel_manager/web/B_20261216_0909_web-socket-burst.md) | B | 并发流式输出挤满 WebSocket 出站队列时丢失正文与终态 | 羿寒 王 | 无独立 D：复用每连接有界队列和独立发送协程，沿用现有事件格式与会话重连机制。 |

<a id="module-southbound-data"></a>

## southbound/data

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [B_20261209_1436_enterprise_export_download](channel_manager/B_20261209_1436_enterprise_export_download.md) | B | 企业版资产导出下载 400/502，且 HTTP 北向仅企业版挂载 | whds5279 | 无独立 D：企业平面 download 按 token/url 分流，缺路由三元组改为 400，资产 HTTP 北向只在企业版挂载。 |
