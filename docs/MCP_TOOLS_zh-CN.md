# LabelImg2 MCP 工具参考（供智能体读取）

本文是工具手册。具体图片范围、类别、标注口径和是否允许返工，以用户本次指令为准。只用 LabelImg2 MCP 操作当前授权项目，不操控用户主窗口，不在磁盘上直接读写标签。

## 工具一览

不同客户端可能显示 `labelimg2.start_task`，也可能只显示 `start_task`。实际名称和参数以当前连接的 `tools/list`（客户端提供的工具列表）为准。若任务所需的工具缺失，说明缺少哪一个，让用户更新或重连；不要用整张覆盖代替局部修改。旧安装版仅重连不会出现新版工具。

| 工具 | 用途 | 调用参数 |
| --- | --- | --- |
| `list_tasks` | 列出用户新建的任务页，查看名称、任务 ID、类型、状态和进度。 | 无参数。只领取用户明确分给你的任务；不要自行改领另一项。 |
| `claim_task` | 领取一个待领任务并取得第一张图；同一连接重复领取自己的运行中任务会返回当前图。 | 必填 `task_id`。可选 `worker_name`（任务页显示的智能体名）、`instructions`、`classes`，后两项只在初次领取前更新任务规则。 |
| `current_task_image` | 用原领取连接重新取得本任务当前待标图，例如超时后确认，或收到 `continuation_required`。 | 必填 `task_id`。其他连接无权取图或提交。 |
| `task_status` | 查看项目类别、格式、任务进度和待复核清单，不写入也不切图。 | 可选 `task_id`；不传时查看活动任务或最近任务。可读 `classes`、`format`、`active`、`staged_count`、`staged_mode`。 |
| `list_images` | 分页查找候选图，不领取、不锁定。 | 可选 `folder`（项目相对目录）、`contains`（文件名包含）、`unlabeled_only`、`staged_only`、`offset`、`limit`（1–200，默认 100）。返回 `images` 和 `next_offset`；即使本页为空，也要继续到 `next_offset: null`。 |
| `inspect_image` | 只读取一张候选图，用来判断是否入选。 | 必填 `image`，传 `list_images` 返回的准确相对路径。已领到的当前图不需要再次读取。 |
| `start_task` | 领取新任务，或在用户授权后续做。成功领取会直接返回第一张图。 | 新任务传 `instructions`，加 `use_staged: true`、`images`、`count`、`all_remaining: true` 四选一。可选 `classes`（准确类别名数组）。续做时只传 `resume_task_id`。 |
| `preview_box` | 实时显示一只临时框，不保存、不前进。 | 三项图片凭证，以及 `box_id`（1–2000）和 `box`。每张图重新编号；相同编号替换之前的预览。 |
| `submit_and_next` | 新建整图标签、整图返工，或标记待复核；返回下一张。 | 三项图片凭证，以及 `outcome`：`annotated` 需完整 `boxes`；`empty` 只用于确认无目标；`review` 需 `reason`，不写标签。返工中用 `annotated` / `empty` 会替换整张原标签。 |
| `edit_labels_and_next` | 只补漏框，或只替换指定类别的框；返回下一张。 | 三项图片凭证，以及 `mode`、`boxes`。仅 `replace_classes` 模式须传 `class_ids`。只适用于返工中已授权修改的现有标签。 |
| `patch_labels_and_next` | **优先用于返工。** 一次提交这张图的改框、补框和删框；返回下一张。 | 三项图片凭证和 `operations`；`update`/`delete` 使用本图 `previous_annotations` 里的 `box_id`。确认无需修改时传 `operations: []`。 |
| `request_rework` | 在用户明确要求返工后，直接打开新返工任务。 | 必填 `instructions`。传 `task_id`（原任务），按需加 `scope: "completed"`（默认）、`scope: "all"` 或 `images`，三者不能混用；或者只用 `use_staged: true` 领取人工选好的返工范围。两种方式均可选 `classes`。 |
| `start_rework` | 兼容旧客户端：获取正在运行的返工任务当前图。 | 必填 `rework_id`。已拿到图就不用调用。不能用它启动或恢复已停止任务。 |

`images` 参数是最多 10000 个项目相对路径，不传绝对路径。普通任务会跳过已有标签（包括空标签）；`count` 和 `all_remaining` 从用户当前图片位置起算，若要准确挑满指定数量的未标图，先用 `list_images(unlabeled_only=true)` 选图。

## 图片凭证、类别和坐标

- **v2.9.13 起优先用类别名称**：若工具参数中包含 `class_name`，预览、提交、追加、局部更新的框都可用它代替 `class_id`，如 `{"class_name":"person","cx":320,"cy":240,"w":100,"h":150}`。只改类别用 `{"op":"update","box_id":1,"class_name":"person"}`。准确匹配本项目的名称（含大小写及空格），只提交允许的类别。名称错误、重名、越权或同时提供的编号不一致，均不保存；按当前类别表修正后再提交本图。不要猜测编号。
- 旧的 `replace_classes` 可用 `class_names` 字符串数组代替 `class_ids`，不可同时传。工具版本不支持名称时才按完整类别表精确查找编号。前后对比与恢复只在桌面任务页执行，不由智能体调用。

- **三项图片凭证**：预览或提交时，从本轮返回原样复制 `task_id`、`image_token`、`image_revision`；每次收到下一张或续做，都换成新返回的值。
- **图片内容**：领图、提交和 `inspect_image` 的结果可能同时包含 JSON 文本块与图像块。直接看返回的图，不主动为同一张图再请求一次。客户端不能显示图片时应停下，不凭文件名猜测。
- **类别**：`classes` 是完整类别表，`class_id` 是其中从 0 开始的索引。只标注 `allowed` 允许的类别，但不要按 `allowed` 重新编号。按精确名称匹配，保留大小写和空格。
- **坐标**：使用方向校正后原图的 `width × height`，不是 `preview_width × preview_height`。中心坐标从左上角量起，x 向右、y 向下；宽高为正，四角都必须在图内。角度为顺时针度数；水平框用 `angle_deg: 0`，普通 YOLO 不接受非零角度。

框对象示例（类别和数值须按当前图实际填写）：

```json
{"class_id": 3, "cx": 120, "cy": 80, "w": 36, "h": 24, "angle_deg": 0}
```

## 标注时怎么调用

1. 用户在 LabelImg2 创建任务页后，用 `list_tasks` 找到用户指定的名称/ID，然后调用 `claim_task(task_id=..., worker_name=...)`。任务类型已由用户选定：`annotation` 是打新标签，`rework` 是修改已有标签。每个并行智能体应使用独立的 MCP stdio 连接（独立桥接进程），不要让两个智能体共享同一个 MCP 连接。只有一个待领任务时，旧提示词的 `start_task(use_staged=true)` 仍能领取；有多个时必须用具体 ID，不能猜。只有用户要求自行挑图，才用 `list_images`、必要时 `inspect_image`，然后将路径传给兼容工具 `start_task(images=...)`。
2. 看当前返回的图片。默认每张图一次性提交，只有用户明确要逐框实时预览，才在定位到每个目标时调用 `preview_box`。预览不会保存。
3. 普通标注或用户明确要求整图重做时，调用 `submit_and_next`。没有目标才交 `empty`；不确定时交 `review`，写明原因。成功后直接处理下一张。
   当用户正在人工编辑还未发给你的下一张图时，可能收到 `continuation_required: true` 和 `manual_edit: true`，这时没有新的图片凭证。不要提交、跳过或高频轮询；等人工编辑结束再调用 `current_task_image`。人工保存的图片会计为已处理，不会再发给你覆盖。
4. 收到 `complete: true` 或达到用户指定范围即停止。超时或收到 `continuation_required: true` 时先查 `task_status(task_id=...)`；仍是原领取连接时用 `current_task_image` 取得有效图片凭证。用户点击任务页签的「×」并确认后会停止并删除任务记录、释放剩余图片，旧任务 ID 和凭证不再有效；仅切换页签不会停止。正常断开连接或关闭软件会暂停任务；异常断开若仍显示运行中，请让用户使用页内「停止当前任务」，保留记录，再点击「重新开放领取」。只有用户授权并重新开放领取后，才重新调用 `claim_task`，不要重发旧凭证。旧任务使用兼容的 `resume_task_id`。

## 单框返工：`patch_labels_and_next`

领到返工图片后，用 `previous_annotations` 核对每个原框。每个原框有当前图片凭证下有效的 `box_id`，下一张图必须使用新返回的 ID。不要把 `preview_box` 的预览编号当成旧框 ID。一次提交全部改动：

```json
{
  "task_id": "<当前任务 ID>",
  "image_token": "<当前图片 token>",
  "image_revision": "<当前图片版本>",
  "operations": [
    {"op": "update", "box_id": 1, "class_id": 3},
    {"op": "add", "box": {"class_id": 2, "cx": 120, "cy": 80, "w": 36, "h": 24, "angle_deg": 0}},
    {"op": "delete", "box_id": 4}
  ]
}
```

上例是**修改 1、新增 1、删除 1**。`update` 只传 `class_id` 时，原框的位置、尺寸和角度不变；要调整几何时，改传完整的 `box`，不要同时传顶层 `class_id`。一个旧框只能提交一项操作；不重新提交未改的旧框。`operations: []` 核查通过并切图，不重写标签。若 `previous_annotations_unavailable` 或无法判断，用 `submit_and_next(outcome="review", reason=...)` 请求复核，不用 `empty` 冒充通过。

三项计数按成功保存的实际操作累计，可从 `task_status` 的 `rework_stats` 读取。原框未实际变化的操作不计数，重试也不重复计数。旧工具提交的整类替换或整图覆盖如果无法准确分类，计为 `unclassified_images`，不会猜成新增或删除。

## 兼容旧版：`edit_labels_and_next`

先通过已有返工入口领取。对已授权改动的旧标签，领图会返回 `previous_annotations`（含 `label`、`class_id` 和原图坐标 `corners`）；先用它比对旧框。若返回 `previous_annotations_unavailable` 或无法核对，不要用整图覆盖代替，提交 `review` 并说明原因。

**只补漏框**：用 `mode: "append"`，`boxes` 只提交本次发现的漏框。不要传 `class_ids`，也不要重新提交旧框。没有漏框可传 `boxes: []`，原标签不改动并继续下一张。

**只改指定类别**：用 `mode: "replace_classes"`。在 `class_ids` 列出要替换的旧类别 ID，`boxes` 放这些类别的最终替换框。指定类别的旧框会**整组**替换；若只想移动其中一个框，其余需要保留的同类框也要包含在最终替换名单里。不要传其他类别的旧框。要改类时，`class_ids` 只列旧类，`boxes` 用目标类 ID，目标类原有的框仍保留。只有用户明确要求清空指定类别，才用 `boxes: []`。

下面是在返工中只替换类别 ID 3 的参数示例。凭证用当前返回值，类别和坐标不能照抄：

```json
{
  "task_id": "<当前任务 ID>",
  "image_token": "<当前图片 token>",
  "image_revision": "<当前图片版本>",
  "mode": "replace_classes",
  "class_ids": [3],
  "boxes": [{"class_id": 3, "cx": 120, "cy": 80, "w": 36, "h": 24, "angle_deg": 0}]
}
```

工具会保留范围之外的旧框，实际修改前备份原标签。若原标签在入队后被修改，不得重试覆盖；检查状态中的 `protected_images` 并告知用户。返工任务可能包含尚无标签的图片；对这种图，只在用户授权且确实要新建标注时使用普通 `submit_and_next`。

## 结束汇报

以 `task_status(task_id=...)` 为准：汇报 `annotated`、`empty`、`skipped`、`review_count` 和 `remaining`；逐条列出 `review` 中的图片路径与原因。返工时，如有 `protected_images`，单独列出保留原结果的图片。
