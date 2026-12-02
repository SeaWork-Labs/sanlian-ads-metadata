# Creation Field Source Map

Read this guide before composing any legacy campaign/unit/creative save or 2.0 project/media save. It answers a different question from the endpoint schemas: **where each selectable value comes from**.

The save reference remains authoritative for field shape and constraints. This guide only routes values to their source.

## Source Types

- **Query first** — call the linked lookup in the current account and context. Never use a remembered or hard-coded value.
- **Previous result/current state** — use an ID returned by a preceding successful write/query, or the complete current object returned by a read-before-write query.
- **User decision/input** — ask the user in business language, then validate against the save reference. No metadata endpoint supplies the value.
- **Not covered** — the current skill set has no authoritative lookup. Do not invent a value or probe the save endpoint. Ask the user to configure/select it in the delivery platform or contact Bilibili operations, or omit it when optional.

Every lookup is sequential and reused within the current task. An empty result means unavailable; it never permits a hard-coded fallback.

## Shared Dependency Order

1. Account and delivery structure.
2. Promotion purpose.
3. Promotion content.
4. Concrete promotion object.
5. Optimization target and bid guidance.
6. Targeting.
7. Placement/template.
8. Deliverable material.
9. Landing page, selling point and components.

Do not query later steps before the user has confirmed earlier choices because most results depend on those choices.

## Legacy Campaign

Save schema: 505 计划保存.

| Save value | Source | Required action |
|---|---|---|
| `campaign_id` on edit | Previous result/current state | Use the ID from campaign creation or 506 计划查询; never find it by similar name alone. |
| `campaign_name` | User decision/input | Ask for the name and validate length/content. |
| `promotion_purpose_type` | Query first | [507 查询计划可用推广目的](507_查询计划可用推广目的.md). Present returned business labels; keep the numeric value internal. |
| budget type and amount | User decision/input | Explain daily/unlimited/total budget and yuan amount; show live-spend impact before confirmation. |
| `ad_type` | User decision/input | Ask whether this is all-traffic or search advertising; validate with the save schema. |

## Legacy Unit

Save schema: 509 单元保存.

| Save value | Source | Required action |
|---|---|---|
| `campaign_id` | Previous result/current state | Use the verified campaign ID from the preceding step. |
| `unit_id` on edit | Previous result/current state | Use 510 单元查询 or the creation result. |
| `promotion_content_type` | Query first | [512 查询单元可用推广内容](512_查询单元可用推广内容.md), using the confirmed promotion purpose. |
| App package IDs | Query first | [514 获取可投放的应用列表](514_获取可投放的应用列表.md). Keep Android/iOS/Harmony IDs from the same returned resource. |
| Game ID and sub-package | Query first | [519 获取上架游戏列表](519_获取上架游戏列表.md). Keep paired fields from one returned item. |
| B mini app/game IDs and related fields | Query first | [1697 获取可投 B 小程序/小游戏](1697_获取可投B小程序_小游戏.md); use the correct `sort` and preserve related IDs from one item. |
| Live room | Query first | [515 获取直播间信息](515_获取直播间信息.md). |
| Live reservation | Query first | [516 获取预约直播间信息](516_获取预约直播间信息.md) or [517 根据 MID 查询直播预约](517_根据mid查询直播预约.md). |
| Goods item | Query first | [518 获取商品列表](518_获取商品列表.md). |
| Archive identity and public metadata | Query as needed | [Bilibili 公开稿件信息查询](bilibili_公开稿件信息查询.md) resolves avid/bvid, UP owner, title, description, cover and pages from a BVID/video URL. It is independent of account-scoped MAPI lookups and must not automatically trigger one. |
| Account-selectable archive/video | Query first or user-selected verified content | Use [531 查询可投放稿件](531_查询可投放稿件.md) when the task specifically needs the archives selectable by the current advertiser account. This is a separate MAPI capability, not a follow-up required by the public lookup. |
| WeChat mini-program/game ID and path | Query first | Use [22734 获取可投微信小程序/小游戏](22734_获取可投微信小程序_小游戏.md) by `account_id` (`owner_type=2` for the account's organization assets, no `team_id` needed), or the organization asset list in 1958 组织微信小游戏管理, after resolving a `subject_type=1` organization. For legacy string `game_id`, use the returned `origin_id`; use its paired `game_url` as the path. Require `audit_status=2` and `state=1`. |
| `target` dimensions and values | Query first | [520 查询单元可选定向维度](520_查询单元可选定向维度.md). Use only dimensions and children returned for this context. |
| `target_package_id` and audience package IDs | Not covered | DMP/target-package management is outside this package. Ask the user to choose an existing valid package or omit it. |
| `cpa_target`, `deep_cpa_target`, `assist_cpa_target`, no-bid capability | Query first | [513 查询单元可选优化目标](513_查询单元可选优化目标.md). |
| CPA/deep/assist bid range or suggestion | Query first | [522 优化目标二阶段出价区间](522_优化目标二阶段出价区间.md), after the optimization target is fixed. |
| CPC/CPM bid, budget, dates, dayparting, speed, search words | User decision/input | Ask for business values and validate format/range against 509. Never manufacture defaults hidden from the user. |
| `ad_product_id` (industry product, 行业产品) | Not covered | Optional for any promotion purpose; this is the product field most projects need. The lookup (industry product center 查询产品, doc 677) is outside this package. Require a user-confirmed ID that belongs to a product library shared with the current account, or omit it. The lookup returns the ID as a 19-digit string: send it as int64 without float rounding. |
| `bd_product_id` (关联种草产品, brand SPU list) | Not covered | Only for promotion purpose 品牌传播 on accounts with SPU-binding permission; omit in every other case, since an account without that permission gets a hard rejection. The lookup (查询账户品牌关联产品信息, doc 1789) is outside this package; an empty list there means omit. Once bound, it cannot be removed or changed: on edit, send back exactly the saved IDs from the project detail. See the Product section of 3360 项目保存. |

## Legacy Creative

Save schema: 524 创意保存.

| Save value | Source | Required action |
|---|---|---|
| campaign/unit IDs and existing creative IDs | Previous result/current state | Use verified results from the preceding saves or 506/510/525 创意查询. |
| channel, scene, `template_group_id`, button, advertising mark, required content and length rules | Query first | [527 查询创意可投放位置](527_查询创意可投放位置.md), after unit and promotion content are known. |
| title, description and creative name | User decision/input | Ask the user or derive only when the user explicitly requests generation; validate against 527 and 524. |
| image/cover `material_id` | Query/upload first | Use the image list/upload/URL-import flow in 1890 图片管理. |
| local video | Query first | [530 查询可投放本地视频](530_查询可投放本地视频.md); upload through the material skill first if missing. |
| archive public identity/details | Query as needed | [Bilibili 公开稿件信息查询](bilibili_公开稿件信息查询.md) returns avid/bvid, UP owner, title, description, cover and pages. It is a standalone public lookup. |
| account-selectable archive and its source/IDs | Query first | Use [531 查询可投放稿件](531_查询可投放稿件.md) only when the task needs the current account's selectable archives. [529](529_查询可投放稿件视频mid.md), [536](536_查询可投放开放空间mid.md) and [538](538_查询合伙人授权任务列表.md) provide source-specific context. |
| dynamic and source | Query first | Choose the matching origin: [532](532_查询可投放可用动态mid.md) → [533](533_查询可投放mid下动态.md), [534 手动绑定](534_查询可投放手动绑定动态.md), or [535 花火商单](535_查询可投放花火商单动态.md). Do not mix fields across origins. |
| playable | Query first | [1829 查询可投放试玩素材](1829_查询可投放试玩素材.md). |
| ordinary/high-energy landing page | Query first or user input | Query [537 查询高能建站落地页](537_查询高能建站落地页.md) for platform page IDs; a third-party URL is user input and must satisfy the schema. |
| paused-ad landing page | Query first | [1887 查询暂停广告落地页](1887_查询暂停广告落地页.md). |
| Bilibili creator space MID | Query first | [536 查询可投放开放空间 MID](536_查询可投放开放空间mid.md). |
| promotion selling point | Not set by save | Creative save (524) ignores `promotion_selling_point` and query (525) no longer returns it. Pick the ID from [1942 查询可用推广卖点](1942_查询可用推广卖点.md) for the confirmed promotion content, then apply it with batch creative operation 46 (544). Goods component `feature` is separate selling-point text and still works. |
| Story component | Query first | Use the Story component list in 600 Story 组件管理; use [1722 查询稿件配置组件信息](1722_查询稿件配置组件信息.md) when the required value is archive-specific component configuration. |
| comment component or native anchor | Query first | Use the matching list/detail endpoint in `bilibili-sanlian-ads-assets`; component families are not interchangeable. |
| brand space, qualification IDs/package, business category, monitoring group | Not covered | Require a verified value already configured in the platform or omit it. Do not discover by save retries. |

## 2.0 Project

Save schema: 3360 项目保存.

| Save value | Source | Required action |
|---|---|---|
| `promotion_id` on edit and complete editable baseline | Previous result/current state | Use 3374 项目查询. Editing is a full save; begin from the complete current object. |
| name, ad type, media mode, budget, dates, dayparting, search settings | User decision/input | Explain choices and effects. `media_mode` changes material quota behaviour and must be explicit. |
| promotion purpose/content | Query first | [507](507_查询计划可用推广目的.md) → [512](512_查询单元可用推广内容.md). |
| concrete promotion object | Query first | Use the same 514/519/1697/515/516/517/518 resource mapping as legacy units. For a WeChat mini game, query 1958, use the returned numeric asset `id` plus its paired `game_url`, and require approved/on-line state. Industry/brand product values remain **not covered**. |
| optimization targets and bid guidance | Query first | [513](513_查询单元可选优化目标.md) → [522](522_优化目标二阶段出价区间.md). |
| targeting | Query first | [520 查询单元可选定向维度](520_查询单元可选定向维度.md). DMP package IDs remain not covered. |
| `promotion_scene.channel_id` / `scene_id` | Query first | 3363 模板组列表 and 3364 模板组场景. Apply the save reference's accepted-value constraints; do not blindly echo every returned scene. |

## 2.0 Media Registration And Binding

Schemas: 3371 素材查询/注册 and 3361 项目与素材绑定.

| Save value | Source | Required action |
|---|---|---|
| `media_id` | Query/register first | Reuse `media_id` returned by 530/531 when present; otherwise register exactly once through 3371. A creative-centre `material_id` is not a `media_id`. |
| template group, button, title/description limits, material specifications | Query first | 3363 模板组列表, in the confirmed project context. |
| title/description text | User decision/input | Validate against the returned template limits. |
| image/video/archive/dynamic/live/playable source | Query/upload first | Use the same material lookups above, then register only when no valid `media_id` exists. |
| landing page and paused page | Query first or user input | [537](537_查询高能建站落地页.md), [1887](1887_查询暂停广告落地页.md), or a user-provided third-party URL allowed by 3361. |
| selling point | Not supported | Binding (3361) ignores the old `component.selling_point`; do not send it. Goods component `feature` is still accepted as selling-point text. |
| Story/comment/native component | Query first | Use the matching component family in `bilibili-sanlian-ads-assets`; confirm type and ID together. |
| creator space MID | Query first | [536 查询可投放开放空间 MID](536_查询可投放开放空间mid.md). |
| WeChat mini-game jump | Query first | Query 1958 组织微信小游戏管理; use the numeric asset `id` and paired `game_url`, requiring approved/on-line state. |
| brand space, qualification IDs/package, monitoring group | Not covered | Require a verified existing platform value or omit it. |

## Before The Final Preview

Build a field-source checklist for the actual request. Every populated selectable field must point to:

- the exact response item from a lookup in this run;
- a verified current object/preceding write result;
- an explicit user input; or
- a documented constant/default that the save reference permits and that the preview discloses when it affects behaviour.

If any field has no source, do not compose or submit the save. Tell the user which value is unavailable and whether it must be configured in the delivery platform or obtained from Bilibili operations.
