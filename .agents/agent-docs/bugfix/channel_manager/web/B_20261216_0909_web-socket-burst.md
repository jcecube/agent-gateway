---
id: B_20261216_0909_web-socket-burst
title: 并发流式输出挤满 WebSocket 出站队列时丢失正文与终态
type: B
author: 羿寒 王
author_email: 2127132571@qq.com
modules: [agent_gateway/channel_manager/web, agent_gateway/routing]
files:
  - agent_gateway/channel_manager/web/web_connect.py
  - agent_gateway/routing/base_ws_channel.py
  - tests/unit_tests/channel/test_base_ws_channel_outbound_queue.py
designs: []
design_note: 复用每连接有界队列和独立发送协程，沿用现有事件格式与会话重连机制。
---

# 并发流式输出的 WebSocket 投递

[JiuwenSwarm #15880](https://github.com/openJiuwen-ai/jiuwenswarm/issues/15880) 中两路模型输出共用 WebSocket。不同会话的分片交错到达，发送协程只能合并相邻且元数据一致的分片。队列积满 512 帧后，非阻塞入队直接丢弃后续帧，浏览器可能同时错过正文、最终回答和空闲状态。

## 处理方式

Web 广播先投递到就绪连接，拥塞连接并行等待。可选状态提示优先让位，普通数据按连接串行入队，脱敏缓冲的尾部文本先于最终回答发送。单帧等待空位超过 250 ms 时记录失败并尝试以 1013 关闭该连接，避免共享分发循环无限等待。关闭通知在同一时间上限内完成或退出。

断开时，若队列已满，独立等待结束哨兵入队。发送协程正常排空时读到哨兵后退出。若网络写入先失败，则立即取消未完成的哨兵入队任务，避免空等 5 秒。Windows 上使用高分辨率计时区分快速重连的注册顺序，继续按同一用户和会话匹配后继连接。

## 验证

Windows、Python 3.12.14，基线 `0ee0bbe`。出站队列测试文件在基线上 6 项失败、13 项通过，修复后 19 项通过。新增用例覆盖会话交错、慢连接隔离、队列满时正常断开和写失败、快速重连、生产者取消、并发控制帧顺序。

用 `WebChannel.send` 将两路模拟会话交错发往同一回环 WebSocket。对照组在同一 Gateway 基线上加载 [JiuwenSwarm 发布分支补丁](https://github.com/openJiuwen-ai/jiuwenswarm/pull/15939)。按会话还原文本并逐片核对内容、事件和顺序，另核对各会话的最终回答及空闲状态。下表每格依次为收到的文本片段数和结束信号数。

| 负载 | 原版 | 临时补丁 | 本次修复 |
|---|---|---|---|
| 无额外限速，每路 6,000 片段 | 12,000 / 4 | 12,000 / 4 | 12,000 / 4 |
| 每发送 16 帧等待 16 ms，每路 30,000 片段 | 5,840 / 0 | 60,000 / 4 | 60,000 / 4 |
| 连续突发，每路 650 片段 | 512 / 0 | 508 / 4 | 1,300 / 4 |

临时补丁可跨交错会话合并片段，持续限速时用更少的网络帧发完。本次修复保留连续同源片段的合并边界，通过等待空位吸收短时突发，代价是拥塞下可能延长发送时间。队列上限仍为 512。另用两个回环连接阻塞其中一个发送协程，就绪连接收到最终回答并可继续收取 RPC 响应，阻塞连接以 1013 关闭。
