/* DB-KB Agent · Official Landing Page Script
   - Full ZH / EN bilingual toggle
   - Interactive Synthetic Knowledge Map & Provenance Sandbox (material_driven_kb_v2)
   - Interactive 7-step Build Pipeline & Quick Start Terminal */

(() => {
  'use strict';

  // Optional: set your explicit GitHub repository URL here once published,
  // e.g. 'https://github.com/your-org/db-kb-agent'.
  // When left empty, it auto-detects when hosted on *.github.io/<repo>.
  const SITE_CONFIG = {
    repoUrl: 'https://github.com/Yuxuan1609/db-kb-agent'
  };

  function resolveRepoUrl() {
    if (SITE_CONFIG.repoUrl) return SITE_CONFIG.repoUrl;
    const host = window.location.hostname || '';
    if (host.endsWith('.github.io')) {
      const owner = host.replace(/\.github\.io$/i, '');
      const segs = window.location.pathname.split('/').filter(Boolean);
      const repo = segs[0] || 'db-kb-agent';
      return `https://github.com/${owner}/${repo}`;
    }
    return '';
  }

  /* ==================== I18N DICTIONARY ==================== */
  const I18N = {
    zh: {
      'brand.tag': '循证知识库',
      'nav.why': '核心价值',
      'nav.demo': '交互演示',
      'nav.arch': '系统架构',
      'nav.workflow': '建库流水线',
      'nav.roadmap': '演进计划',
      'nav.faq': '常见 QA',
      'nav.scenarios': '使用场景',
      'nav.quickstart': '快速开始',
      'nav.repoBtn': '快速上手',
      'nav.repoGithub': 'GitHub 仓库',

      'hero.pill': '轻量单层主控 L1 · 并发子代理 · 循证知识图谱',
      'hero.title': '把散落在脚本与文档里的<br><span class="hl">数据知识</span>，沉淀为可信的活地图。',
      'hero.lead': 'DB-KB Agent 读取离线 SQL、DDL、维护探查脚本与交接说明，由 Agent 组织分工整理与交叉核对，交付一套以业务域为入口、以四态溯源为底座的领域知识库——支持对话追问、血缘大屏浏览与小步增量维护。',
      'hero.ctaPrimary': '体验交互式知识地图 →',
      'hero.ctaSecondary': '本地快速启动',
      'hero.trust1': '离线只读，不连生产库',
      'hero.trust2': '每句结论绑定行号出处',
      'hero.trust3': '增量追加与对象版本留痕',
      'hero.ev1': '交接说明要求发运量包含 SENT 与 RETURNED',
      'hero.ev2': 'v1/v2 脚本实际仅筛选 status = \'SENT\' → 自动挂起冲突卡',

      'pillars.p1Unit': '类一等资产',
      'pillars.p1Title': '对象 · 关系 · 文本',
      'pillars.p1Desc': '统一逻辑资产模型，业务域、血缘子图、阅读视图与影响分析全部同源派生。',
      'pillars.p2Unit': '态溯源标签',
      'pillars.p2Title': '事实 · 推断 · 待确认 · 锁定',
      'pillars.p2Desc': '把每句结论的可信度写在明面，无证据即诚实留白，人工确认受写锁保护。',
      'pillars.p3Unit': '双挂载工具',
      'pillars.p3Title': 'L1 主控与子代理共享',
      'pillars.p3Desc': '通过插件注册中心同步挂载，统一投影接口，无需重型本地向量数据库。',
      'pillars.p4Unit': '生产直连',
      'pillars.p4Title': '离线素材与半离线回流',
      'pillars.p4Desc': '脚本标注未执行、SHA-256 指纹留痕，数据完全留在本机，随时按需增量追加。',

      'why.eyebrow': '01 / Why DB-KB Agent',
      'why.title': '不是把文档丢进聊天框，而是沉淀可长期运转的知识资产',
      'why.lead': '临时问大模型可以救急，但换一个人、换一版脚本就会从头再来。DB-KB Agent 把昂贵的通读前置为一次结构化建库，让日常查询、血缘定位和口径演进人人共享。',
      'why.beforeLabel': '常见痛点',
      'why.c1Before': '口径散落在交接文档，真实计算写在 SQL，表结构躺在 DDL，三处从不同屏，口径冲突往往线上对账才暴露。',
      'why.c1Title': '多源并排汇合，冲突自动显形',
      'why.c1After': '以业务域与逻辑对象为锚点，把交接说明、DDL 与多版脚本挂到同一字段和血缘边上，不一致处直接生成待确认问题卡。',
      'why.c2Before': '普通聊天式 AI 回答流利却说不清出处，遇到材料没写明的信息（如时区、跨月规则）容易“顺嘴猜一个默认值”。',
      'why.c2Title': '四态溯源与诚实留白',
      'why.c2After': '每条结论严格区分事实、推断、待确认与人工锁定，带精确文件行号定位；缺少证据就保留未知，绝不替业务脑补口径。',
      'why.c3Before': '人走知识走，每次新人接手或排查指标都要重新翻几十份脚本，个人对话历史无法沉淀成团队共享认知。',
      'why.c3Title': '一次建库，多端同源秒查',
      'why.c3After': '磁盘文件即权威真源，加载为共享内存工作区 KBWorkspace；对话工作台、知识大屏与静态 Markdown 视图读取同一份语义投影。',
      'why.c4Before': '脚本升版或口径调整悄悄发生，看板数据跳变后才回溯排查；重新生成知识库又担心冲掉已经人工确认的结论。',
      'why.c4Title': '增量追加、写锁保护与版本历史',
      'why.c4After': '新批次材料按 SHA-256 指纹局部追加，标出受影响节点但不静默覆写人工锁定结论；对象级版本历史支持查看旧版与相邻差异。',
      'why.noteGrepRag': '<strong>相较于只读 <code>grep</code> 式 Agent 探索或传统分块 RAG</strong>：在数据生成与 ETL 加工梳理的真实使用场景中，由于知识图谱完整保留了逻辑实体、跨脚本有向血缘与管道边界，对<strong>数据上下游关系与整体加工过程</strong>的理解与梳理显著更为优秀。',

      'prov.eyebrow': '02 / Four-State Provenance',
      'prov.title': '四态溯源：把每一句话的可信度写在明面上',
      'prov.lead': '面向数据研发、分析与金融等高严谨场景，“清楚标明哪里缺少证据”远比一段流畅却无出处的回答更有交付价值。',
      'prov.s1Tag': '[事实 | 出处]',
      'prov.s1Title': '原文直接写明',
      'prov.s1Desc': '明确来自交接文档、DDL 或 SQL 代码，绑定内容版本指纹与精确行号/单元格位置，可一键跳回原文。',
      'prov.s1Ex': '例：<code>rebuild_v1.sql:L13</code> 仅筛选 <code>status = \'SENT\'</code>',
      'prov.s2Tag': '[推断 | 出处]',
      'prov.s2Title': '多处证据合理推出',
      'prov.s2Desc': '由脚本 JOIN 条件、表名语义或字段结构归纳得出，明确标示推断依据（如 <code>inferred_from_join</code>），不冒充硬事实。',
      'prov.s2Ex': '例：由 v2 JOIN 推断 <code>warehouse_calendar</code> 为工作日历维表，基数标 <code>unknown</code>',
      'prov.s3Tag': '[待确认 #QID]',
      'prov.s3Title': '缺口与冲突显式挂起',
      'prov.s3Desc': '材料未提供信息或双方口径矛盾时，自动沉淀为独立问题卡挂载到受影响字段与血缘边，等待业务异步拍板。',
      'prov.s3Ex': '例：<code>timezone_unknown</code>（未提供时区）与 <code>count_conflict</code>',
      'prov.s4Tag': '[人工确认 | 锁定]',
      'prov.s4Title': '写锁保护，永不静默覆写',
      'prov.s4Desc': '经业务或负责人确认的口径加写锁；后续追加新脚本如触及锁定内容，必须生成独立提案交人审阅。',
      'prov.s4Ex': '机制：审阅提案携带差异指纹校验，并自动写入对象级版本历史',

      'demo.eyebrow': '03 / Interactive Synthetic Demo',
      'demo.title': '亲手点开一张活地图：发运日报合成样例',
      'demo.lead': '以下全部数据、SQL 与问题卡均取自仓库内置的纯合成 Demo（material_driven_kb_v2），零私有信息。试着点击节点、切换 v1/v2 脚本版本，或点开冲突卡追踪原文行号。',
      'demo.topbarMeta': '业务域：dispatch / warehouse · 3 节点 · 3 关系边 · 2 开放问题卡',
      'demo.canvasHint': '点击图中任意数据表或下方问题卡，右侧实时联动检查器与原文行号',
      'demo.issue1Btn': '发运量是否包含 RETURNED 的口径冲突',
      'demo.issue2Btn': '发运日期时区与 09:00 调度未说明',

      'arch.eyebrow': '04 / Architecture & Asset Model',
      'arch.title': '极简单层宿主，加上三类一等逻辑资产',
      'arch.lead': '舍弃臃肿的多层认知循环与重型本地向量库，保留 L1 主控、并发子代理与双挂载插件体系，让确定性代码与 Agent 语义推理各司其职。',
      'arch.l1Name': '交互层',
      'arch.l1b1Title': '三栏会话工作台 <code>/</code>',
      'arch.l1b1Desc': '会话树管理、斜杠命令与可折叠思考流、实时 Token 计数器、右侧任务/资产速览与待确认收件箱。',
      'arch.l1b2Title': '知识拓扑大屏 <code>#/atlas</code>',
      'arch.l1b2Desc': '业务域导航、血缘 DAG 拓扑、字段检查器、原生 SQL 预览、对象版本历史与“就此提问”联动。',
      'arch.l2Name': '宿主内核',
      'arch.l2b1Title': '单层主控 L1 (<code>L0_5_1Manager</code>)',
      'arch.l2b1Desc': '负责用户对话、SOP 编排、工具调度与子代理报告审阅，全局上下文集中可见。',
      'arch.l2b2Title': '受管子代理 (<code>custom_subagent</code>)',
      'arch.l2b2Desc': '支持 sync / batch / async 三态并发，复用工具白名单与宿主任务池。',
      'arch.l2b3Title': '工程底座',
      'arch.l2b3Desc': 'SQLite 会话树、Checkpoint 恢复、上下文 Compact 压缩、只读启动自检与结构化日志。',
      'arch.connectorPlugin': '▼ core/plugin_registry.py · 插件双挂载（同步挂载至主控与子代理，注入提示词与 API 路由） ▼',
      'arch.l3Name': '核心业务模块',
      'arch.l3b1Title': '<code>catalog_builder</code> 建库与追加',
      'arch.l3b1Desc': '离线解析、Schema 同构候选、业务关联与负载分片、增量追加，以及单阶段后处理 <code>catalog_finalize</code>。',
      'arch.l3b2Title': '<code>db_kb</code> 查询与维护',
      'arch.l3b2Desc': '<code>db_kb_search</code>、<code>db_kb_get_lineage_context</code>、<code>db_kb_inspect_script</code>、<code>db_kb_history</code> 等 ~20 个受控工具。',
      'arch.l4Name': '权威资产与投影',
      'arch.l4b1Title': '磁盘权威真源',
      'arch.l4b1Desc': '<code>kb.yaml</code>、<code>graph/nodes|edges.yaml</code>、<code>texts/</code>、原生版本化 <code>scripts/</code> 与 SHA-256 来源快照。',
      'arch.l4b2Title': '三级同源投影',
      'arch.l4b2Desc': 'Catalog 全局 → 业务域 → 具体资产；静态 Markdown 视图、Agent 工具与 Web 大屏共用同一份投影。',
      'arch.noteOptional': '<strong>内置轻量化 Agent Runtime 为可选项</strong>：<code>host/</code> 提供的单层 <code>L1 + custom_subagent</code> 运行时用于开箱即用，但并非强绑定；<code>db_kb</code> 与 <code>catalog_builder</code> 的工具契约、投影视图及 HTTP 接口均可<strong>部分或完全植入第三方 Agent 框架</strong>（如 Codex、自研编排器或企业工作台）。',

      'model.c1Tag': '① 来源封装 · 证据底座',
      'model.c1i1': '基于 SHA-256 内容指纹标识版本，内容变更才生成新版本；路径仅作为出现位置记录。',
      'model.c1i2': '绑定精确来源版本与位置：SQL 行号、表格单元格、文档标题路径或 PDF 页码。',
      'model.c1i3Title': '独立脚本验证状态',
      'model.c1i3': '每个版本独立标记未执行 / 静态检查 / 样例验证，升版不自动继承旧验证状态。',
      'model.c2Tag': '② 三类一等逻辑资产',
      'model.c2i1': '表、视图、例程与一等管道对象；内嵌字段字典与上下游角色，可跨多业务域共享而不复制。',
      'model.c2i2': '区分有向加工 <code>lineage</code>（带字段映射）与 <code>association</code>（无依据时基数诚实写 <code>unknown</code>）。',
      'model.c2i3': '承载业务指标、规则、问题卡与长 SQL 脚本真源，以可核验 <code>claims</code> 与 <code>links</code> 挂载到图谱。',
      'model.c3Tag': '③ 自动派生与维护能力',
      'model.c3i1Title': '逻辑实体归并',
      'model.c3i1': '经人工确认的同构 Schema 与时间批次变体归并为单一逻辑节点，接通跨库断开的血缘。',
      'model.c3i2Title': '影响分析与开放清单',
      'model.c3i2': '新脚本替代旧版时自动反查受影响的节点、边与规则文本，并汇总全库未决问题。',
      'model.c3i3Title': '对象级版本历史',
      'model.c3i3': '每次提交自动留痕，支持查看旧版与相邻差异；历史独立存储，故障时优雅降级。',

      'wf.eyebrow': '05 / Build & Append Pipeline',
      'wf.title': '插件只给确定性能力，编排与判断归 L1 和人',
      'wf.lead': '每一步都是显式单次调用并落盘回执，可中断、可续跑、可审计。点击任意阶段查看该步职责与产物。',
      'wf.s0Title': '解析与候选',
      'wf.s0Short': '原件快照、解析与 Schema 候选',
      'wf.s1Title': '人工确认',
      'wf.s1Short': '确认同构/迁移关系并冻结',
      'wf.s2Title': '分片派包',
      'wf.s2Short': '复用快照，按业务与负载聚类',
      'wf.s3Title': '并发加工',
      'wf.s3Short': '子代理受控阅读与结构回传',
      'wf.s4Title': '校验与审阅',
      'wf.s4Short': 'M3 契约校验 + L1 逐份把关',
      'wf.s5Title': '分步发布',
      'wf.s5Short': '装配、语义收敛、迁移与发布',
      'wf.s6Title': '加载与追加',
      'wf.s6Short': '冷加载大屏，按需局部增量',
      'wf.div1Title': '确定性程序负责',
      'wf.div1Desc': '对象身份、SHA-256 指纹、证据位置格式、写锁与发布事务。容错率低的底线交给代码严格把守。',
      'wf.div2Title': 'Agent 负责',
      'wf.div2Desc': '通读材料、归纳业务语义、识别潜在冲突、编排并发子代理，并在日常查询中按证据链路作答。',
      'wf.div3Title': '人负责',
      'wf.div3Desc': 'Schema 等价/迁移裁定、口径冲突拍板与锁定内容批复。只在关键决策门介入，确认后持续生效。',
      'wf.deepTitle': '深入 Pipeline 架构详解：实体表 vs 逻辑表 · Pipeline 节点处理',
      'wf.deepDesc': '查看同构 Schema 与时间批次如何归并为逻辑表缝合断链，以及如何用一等 temp_pipeline 节点把 M×N 临时表迷宫折叠为清晰漏斗。',
      'wf.deepBtn': '阅读 Pipeline 详解页 →',

      'rm.eyebrow': '07 / Roadmap & Engineering TODOs',
      'rm.title': '核心底座已收口，演进聚焦算法专项与前端体验',
      'rm.lead': '当前主干功能已完成阶段收口，后续进入按真实使用反馈持续打磨的慢优化阶段；各专项边界独立，可分别验证、互不阻塞。',
      'rm.stOngoing': '持续优化',
      'rm.stPlanned': '分批迭代',
      'rm.t1Title': '算法专项 ①：分类与分片聚类（prepare）',
      'rm.t1Desc': '围绕结构血缘、语义提及、路径信号与负载估计，进一步提升大规模材料切分的稳定性与均衡度。',
      'rm.t1i1': '消除非核心源表在主责分片归属上受共现频率与字典序带偏的问题',
      'rm.t1i2': '量化“小簇但高阅读负载”的分片切口，改善子代理并发长尾耗时',
      'rm.t1i3': '校准目录路径权重，避免文档被目录结构误派到不相关业务簇',
      'rm.t1i4': '围绕宏观逻辑图与一等管道重校准聚类评估指标，坚持固定输入单变量对照',
      'rm.t1i5': '补齐极端拓扑（如大星型、强连通或浅层簇）下的单片过大硬兜底拆分，防止条件切分失效时放行超大单分片',
      'rm.t1Foot': '边界原则：算法演进保持可复现对照，日常增量追加不因此触发整库重切。',
      'rm.t2Title': '算法专项 ②：Post-Shard 后处理与语义收敛',
      'rm.t2Desc': '聚焦跨片语义汇合、表格结构解析与非生成阶段耗时，在不牺牲证据严谨度的前提下提速降本。',
      'rm.t2i1': '将表格 / CSV 结构解析进一步规则化，保留同源关联并减少冗余模型调用',
      'rm.t2i2': '建立“原文 → 提取 → 后处理 → 工具 → 答案”逐层归因，只在信息丢失的那一层修补',
      'rm.t2i3': '优化后处理非生成阶段的重复读写与图重算开销，压缩整体装配与发布时长',
      'rm.t2i4': '强化跨业务材料的泛化验证，关注最差轮次而非只看最优单次表现',
      'rm.t2Foot': '边界原则：产物保持轻量、可审计，所有收敛结论仍严格绑定来源证据。',
      'rm.t3Title': '前端专项：工作台、大屏与审阅体验升级',
      'rm.t3Desc': '打通对话提问、拓扑浏览、人工审阅与对象历史之间的最后一公里，提升高频查阅与协作手感。',
      'rm.t3i1': '强化 #/atlas 大屏、审阅收件箱与主会话的双向联动（选择同步、上下文透传、修订回跳）',
      'rm.t3i2': '区分用户手动编辑与 Agent 自主修订路径，提供各自清晰的确认门禁与批量处置',
      'rm.t3i3': '升级证据交互：整组引用联动高亮、源码行窗口预览与一等管道内部步骤画布展开',
      'rm.t3i4': '补齐质量/影响面叠加视图、任意历史版本对比、查询详略偏好与深链分享',
      'rm.t3Foot': '边界原则：前端不做业务语义猜测，源头缺失的知识始终交回建库与追加闭环。',
      'rm.t4Title': '宿主增强：提案指纹绑定与建库断点复用',
      'rm.t4Desc': '围绕长周期维护和跨重启协作，进一步加固审阅安全性与建库中间成果的可复用性。',
      'rm.t4i1': '为锁定提案赋予跨进程重启唯一标识，提交批准/驳回时强制核验已审阅的差异指纹',
      'rm.t4i2': '建库工作区自动登记各阶段成果的输入版本与校验和，中断后按步骤精准续跑',
      'rm.t4i3': '单分片修订时自动标出需重算的下游装配成果，避免整库重复加工',
      'rm.t4i4': '持续精简主控提示词与工具探测往返，降低日常检索与建库编排的冗余轮次',
      'rm.t4Foot': '边界原则：严守单层 L1 + 受管子代理与双挂载插件红线，不引入额外重型中间件。',
      'rm.disclaimer': '注：以上路线代表工程演进方向与待验证专项，按真实反馈分小批推进，不构成固定交付日期承诺。',

      'faq.eyebrow': '08 / Frequently Asked Questions',
      'faq.title': '常见 QA：关于定位、安全与工程边界',
      'faq.lead': '整理了在团队评审和对外交流中最常被追问的 7 个问题，直面架构取舍与能力边界。',
      'faq.q1': '这和直接把 SQL、交接文档丢进大模型聊天框提问有什么本质区别？',
      'faq.a1': '聊天框适合一次性的临时提问，但每次换人、换会话都要重新上传并让模型从头通读，既慢又容易在缺信息时“顺嘴猜默认口径”。DB-KB Agent 把昂贵的通读与交叉核对前置成一次结构化建库，沉淀为带 <strong>SHA-256 指纹与行号出处</strong> 的共享资产；日常查血缘、看字段、溯源秒开，且整个团队读的是同一份持续演进的活地图。',
      'faq.q2': '系统会连接生产数据库，或者自动执行我提供的 SQL 脚本吗？',
      'faq.a2': '<strong>不会。</strong>系统采用彻底的离线只读模式，不要求任何生产库账号或网络连通性。收录的 SQL 仅做静态结构解析与语义阅读，默认统一标注为 <code>unexecuted</code>；如果你在有权限的环境运行了探查脚本，可将脱敏后的导出结果作为新材料半离线回流，系统会将其记录为带时间窗口的观察证据，而不会自动覆写业务结论。',
      'faq.q3': '如果材料里漏写了关键信息（如时区），或者文档和 SQL 写法互相矛盾怎么办？',
      'faq.a3': '这正是四态溯源的价值所在：遇到缺证信息会显式标为 <code>[待确认 #QID]</code> 并保留未知，绝不帮业务脑补默认值；遇到文档与代码冲突（如样例中的 <code>SENT</code> vs <code>RETURNED</code>），会并排保留双方的原文行号证据并自动生成开放问题卡挂载到受影响字段与血缘边，等业务负责人拍板后再由人确认锁定。',
      'faq.q4': '业务脚本升版后需要推倒重跑整库吗？会不会覆盖已经人工确认的结论？',
      'faq.a4': '不需要重跑整库。使用增量追加模式（<code>mode="append"</code>）时，系统会先按 SHA-256 指纹跳过未变化的文件，只解析本批新材料并与已有逻辑对象对齐，列出受影响的节点、边与说明。任何标为 <code>[人工确认 | 锁定]</code> 的结论都受写锁保护——若新材料触及锁定内容，只会生成独立提案进入“待我处理”，经人核对差异指纹后才提交，并自动写入对象级版本历史。',
      'faq.q5': '数仓里同构 Schema、按月分表和临时表特别多，建出来的血缘图不会变成一团乱麻吗？',
      'faq.a5': '不会，项目用两项核心机制专门解决图谱膨胀：第一，底层资产采用<strong>逻辑实体</strong>而非物理表，经人工确认的同构 Schema 与时间批次变体会合并为单一逻辑节点并自动缝合跨库断链；第二，多张内部临时表串起的批处理链会折叠为<strong>一等 <code>temp_pipeline</code> 节点</strong>，把 M×N 压缩边收敛为 M→1→N 宏观漏斗，内部步骤按需分页展开。详细图示见 <a href="./pipeline.html">Pipeline 架构详解页 →</a>',
      'faq.q6': '为什么没有引入重型本地向量数据库？检索和问答效果如何保障？',
      'faq.a6': '数据库知识问答高度依赖精确表名、字段名、血缘拓扑与行号出处，传统纯向量分块容易割裂 SQL 上下文并引入漂移。DB-KB Agent 采用<strong>磁盘权威文件 + 共享内存工作区（<code>KBWorkspace</code>）+ 三层渐进披露</strong>，配合 <code>db_kb_search</code>、<code>db_kb_get_lineage_context</code>、<code>db_kb_inspect_script</code> 三个高阶查询工具按需精读原文，既免除了部署重型向量库的运维负担，又保证了确定性检索与精确引用。',
      'faq.q7': '支持哪些材料格式与大模型？私有数据怎么保证不外泄到 Git 仓库？',
      'faq.a7': '支持常见的 SQL / DDL、维护与探查脚本、Markdown / Word / PDF 说明文档以及表格材料。模型接入完全通过本地 <code>config.yaml</code> 与 <code>.env</code> 配置，日常问答与重型建库（<code>catalog_generation_llm</code>）解耦，可按需选择兼容的大模型供应方。所有原材料、运行产物（<code>runs/</code>）、知识库数据（<code>data/</code>）与日志均留在本地且默认不纳入版本控制。',

      'pipe.crumbHome': '首页',
      'pipe.crumbCurrent': 'Pipeline 架构详解',
      'pipe.heroTitle': '建库与演进流水线：<br><span class="hl">逻辑实体归并</span>与<span class="hl">一等管道节点</span>',
      'pipe.heroLead': '真实数据仓库的离线材料往往充满跨 Schema 同构镜像、按月/按日快照分表，以及动辄数十张临时表串起来的批处理脚本。本页详细拆解 DB-KB Agent 如何通过确定性编排、逻辑实体归并与一等管道折叠，把复杂 SQL 工程收敛为清晰、可追溯且不爆炸的知识图谱。',
      'pipe.anc1': '01 · 七阶段流水线',
      'pipe.anc2': '02 · 实体表 vs 逻辑表',
      'pipe.anc3': '03 · Pipeline 节点处理',
      'pipe.anc4': '04 · 三层同源投影',
      'pipe.s1Eyebrow': '01 / End-to-End Orchestration',
      'pipe.s1Title': '七阶段建库与增量追加：每一步都可审计、可续跑',
      'pipe.s1Lead': '插件不自建后台线程池，也不在黑盒里私自循环重试；所有阶段均由宿主 L1 显式单步推进，并在磁盘落盘标准化回执（catalog-tool-receipt/1）。',
      'pipe.tblCol1': '阶段',
      'pipe.tblCol2': '执行主体',
      'pipe.tblCol3': '核心处理机制',
      'pipe.tblCol4': '容错与边界控制',
      'pipe.roleCode': '确定性程序',
      'pipe.roleHuman': '人工确认',
      'pipe.roleSub': '并发子代理',
      'pipe.roleL1': 'M3 + L1',
      'pipe.roleStep': '单步动作',
      'pipe.roleInc': '增量闭环',
      'pipe.t1Mech': '筛选材料、保存只读原件快照与 SHA-256 指纹；解析 SQL 大纲、文档与表格并定位证据；按表名与结构识别疑似同构 / 迁移的 Schema 候选。',
      'pipe.t1Bound': '只读解析，不调用模型做猜测性合并；分类前显式暂停等待人工决定。',
      'pipe.t2Mech': 'L1 以自然语言仅询问材料未写明的业务等价 / 迁移关系，将用户答复冻结为 <code>schema_decisions</code>。',
      'pipe.t2Bound': '同名与结构相似只作为线索，绝不私自视为等价。',
      'pipe.t3Mech': '复用 <code>scan</code> 解析快照不重复解析；融合血缘结构、语义提及与工作量进行分片聚类，保证每个资产拥有唯一写入主责分片。',
      'pipe.t3Bound': '固定输入与随机种子可确定性复现；输出分批派发建议供 L1 调度。',
      'pipe.t4Mech': '由独立 <code>catalog_generation_llm</code> 角色执行受控阅读：主材料必读、按需材料按行区间读取，回传节点、边与文本草稿。',
      'pipe.t4Bound': '强制留下读取回执；沿用宿主任务池与取消/超时机制，不另造第二套任务表。',
      'pipe.t5Mech': 'M3 校验字段契约、枚举与证据行号格式；通过后 L1 分页通读完整 <code>review / note</code> 报告，决定修订、重派或升级问人。',
      'pipe.t5Bound': '非法草稿在提交前即拦截；已知缺口与边界异常不过滤、如实保留。',
      'pipe.t6Mech': 'L1 依次发起 <code>assemble</code> → <code>synthesize</code>（跨片语义收敛）→ <code>apply</code> → <code>migrate</code>（逻辑归并与视图）→ <code>publish</code>。',
      'pipe.t6Bound': '发布前在隔离候选目录完成校验，核对目标指纹后一次性原子提交。',
      'pipe.t7Mech': '新批次材料按 SHA-256 去重与对齐已有逻辑实体；仅对新增/变更部分生成局部任务并写入对象级版本历史。',
      'pipe.t7Bound': '触及 <code>[人工确认|锁定]</code> 内容时自动路由为带指纹校验的待审提案，绝不静默覆写。',
      'pipe.s2Eyebrow': '02 / Physical Tables vs Logical Entities',
      'pipe.s2Title': '实体表 vs 逻辑表：为什么知识资产底层必须是逻辑实体',
      'pipe.s2Lead': '直接拿物理全限定表名（schema.table_yyyymm）建节点，很快就会出现节点翻倍和跨库血缘断链。DB-KB Agent 将三类一等资产定义为逻辑实体，把物理分布收纳为结构化变体属性。',
      'pipe.leBadTitle': '按物理表直接建点：节点冗余 + 跨库血缘断链',
      'pipe.leBadTag': '断链风险',
      'pipe.leBadCap': '脚本 A 写数仓层 stg_ops.shipment，脚本 B 读集市视图 mart_ops.shipment；再叠加按月分表后缀，整张血缘图在物理层彻底断裂并膨胀。',
      'pipe.leGoodTitle': '逻辑实体归并：单节点承载变体，跨库血缘自动缝合',
      'pipe.leGoodTag': '逻辑真源',
      'pipe.leGoodCap': '经 02 阶段人工确认同构关系后，不同 Schema 与日期批次变体合并为单个逻辑节点，原物理全名全部进入别名索引，跨库断链自动缝合。',
      'pipe.leC1Title': '顶层全局规则显式沉淀',
      'pipe.leC1Desc': '在 <code>catalog.yaml</code> 顶层 <code>meta</code> 区块显式登记 <code>schema_equivalences</code>（同构/投影库规则）与 <code>time_variant_conventions</code>（日期/周期后缀约定），人类读者与 Agent 都能在第一层总览读到。',
      'pipe.leC2Title': '只认人确认过的等价，不盲猜',
      'pipe.leC2Desc': '<code>scan</code> 阶段按短表名和字段结构列出疑似同构候选后主动暂停；只有经人工确认的规则才写入冻结的 <code>schema_decisions</code>，避免把不同业务含义的同名表误合并。',
      'pipe.leC3Title': '节点、边、脚本同步逻辑化',
      'pipe.leC3Desc': '两端逻辑节点归并后，跨 Schema 或跨期重复的加工边合并为同一条逻辑 <code>ObjectRelationEdge</code>；按周/按月改期的同族 SQL 也归入单个逻辑 <code>TextAsset</code> 的版本链，差异一目了然。',
      'pipe.s3Eyebrow': '03 / First-Class Pipeline Node',
      'pipe.s3Title': 'Pipeline 节点的处理：把临时表迷宫折叠成可展开的一等节点',
      'pipe.s3Lead': '复杂批处理脚本常常把 M 张源表送入数十张临时表连续加工，再写出 N 张结果表。DB-KB Agent 用一等 temp_pipeline 节点替代 M×N 笛卡尔积压缩边，宏观清爽、微观可按需下钻。',
      'pipe.pnBadTitle': '传统路径压缩：M × N 笛卡尔积“毛线球”',
      'pipe.pnBadCap': '如果把临时表直接压缩成端到端边，图谱立刻产生 M × N 条跨多跳合成边，不仅画布交叉成团，还会逼迫子代理把同一段加工逻辑重复写几十遍。',
      'pipe.pnGoodTitle': '一等管道节点方案：M → 1 → N 宏观漏斗 + 微观子图',
      'pipe.pnGoodCap': '连通的内部临时表簇被折叠为 1 个一等 temp_pipeline 节点：边数从 M×N 骤降为 M+N，语义只在管道与宿主脚本写一次，内部步骤留在二等子图按需分页展开。',
      'pipe.pnC1Title': '单跳直连精加工，多跳管道解耦',
      'pipe.pnC1Desc': '单跳直接血缘（1-Hop）保留完整 SQL 转换摘要与字段映射；跨多张内部临时表的批处理链从逐边手写中解耦，交由管道节点统一承载端到端加工语义。',
      'pipe.pnC2Title': '默认宏观拓扑 + 按需微观下钻',
      'pipe.pnC2Desc': '<code>#/atlas</code> 拓扑布局与影响面计算默认在宏观图（物理逻辑表 + <code>temp_pipeline</code>）上运行；需要排查某条临时表步骤时，再通过 <code>pipeline_subgraph/1</code> 分页展开内部 <code>step / inst</code> 与精确字段追踪。',
      'pipe.pnC3Title': '与宿主脚本真源双向绑定',
      'pipe.pnC3Desc': '管道节点只保存结构化边界摘要与 <code>host_script_text_id</code> 指针，不把长 SQL 重复内嵌到节点或边上；脚本升版时可直接沿着管道反查所有受影响的下游结果表。',
      'pipe.s4Eyebrow': '04 / Three-Tier Unified Projection',
      'pipe.s4Title': '同一份语义投影，服务静态文档、Agent 工具与 Web 大屏',
      'pipe.s4Lead': '为了避免“一次查询倾倒上百万字符导致截断”或“只给哈希 ID 逼 Agent 盲查”，所有逻辑表与管道节点按三级渐进披露呈现，读与写完全对偶。',
      'pipe.pCol1': '信息层级',
      'pipe.pCol2': '静态阅读视图 (views/)',
      'pipe.pCol3': 'Agent 主干读 / 写工具',
      'pipe.pCol4': '披露内容与设计目标',
      'pipe.pR1Tier': '① Catalog 全局',
      'pipe.pR1Desc': '全局约定（同构 Schema 映射、时间变体规则、问题总览入口）+ 各业务域定位与核心锚点表。',
      'pipe.pR2Tier': '② 业务域 Domain',
      'pipe.pR2Desc': '域综述 + 按 Result / Pipeline / Intermediate / Upstream 分组的紧凑微卡片与具名直接上下游。',
      'pipe.pR3Tier': '③ 具体逻辑资产',
      'pipe.pR3Desc': '业务定义前置、跨 Schema/时间变体清单、紧凑字段字典、管道输入输出边界与来源行号区间；写入受人工写锁保护。',
      'pipe.pR4Tier': '高阶协同查询',
      'pipe.pR4Desc': '跨资产分页检索、带脚本版本的血缘上下文、行窗口源码下钻与对象级历史差异对比。',
      'pipe.ctaTitle': '想亲眼看看四态溯源与血缘联动效果？',
      'pipe.ctaDesc': '回到首页体验交互式发运日报合成沙盒，或查看接下来的演进 TODO 与常见 QA。',
      'pipe.ctaBtn1': '体验交互沙盒 →',
      'pipe.ctaBtn2': '查看 Roadmap & QA',

      'sc.eyebrow': '06 / Real-World Scenarios',
      'sc.title': '不同角色如何把知识地图用进日常工作',
      'sc.lead': '重加工只在建库与追加时做一次；日常在三栏对话工作台提问，在独立大屏看图、定位与追问。',
      'sc.t0': '新人接手',
      'sc.t1': '口径核对',
      'sc.t2': '脚本升版追加',
      'sc.t3': '从零建库',
      'sc.p0Role': '数据分析师 · 接手第一周',
      'sc.p0Quote': '“发运日报有哪些上游表？结果表 ops.daily_dispatch 是怎么加工出来的？”',
      'sc.p0Foot': '也可先在 #/atlas 知识大屏选中对象，再点击“就此提问”带上下文进入会话。',
      'sc.p0Heading': '按业务域切入，快速建立全局图景',
      'sc.p0s1': '<strong>看血缘排布：</strong>在 <code>dispatch</code> 业务域自左向右查看上游源表、参照维表与最终结果表。',
      'sc.p0s2': '<strong>查字段与脚本：</strong>点开结果表即可查看字段含义、生成它的 <code>rebuild_daily</code> v1/v2 脚本。',
      'sc.p0s3': '<strong>沿引用追问：</strong>对话回复中的每个引用均可跳回对应资产与原文行号。',
      'sc.p0s4': '<strong>提前看清雷区：</strong>显式呈现未确认的时区与调度问题，避免把猜测当成事实。',
      'sc.p1Role': '业务 / 指标负责人',
      'sc.p1Quote': '“发运量到底算不算已退回（RETURNED）的订单？交接说明和跑批脚本一致吗？”',
      'sc.p1Foot': '不再靠翻找历史聊天记录或人工口头回忆核对口径。',
      'sc.p1Heading': '把“文档约定”和“代码实现”并排摆在桌面',
      'sc.p1s1': '<strong>定位指标资产：</strong>进入 <code>dispatch_count</code> 文本资产，所有相关声明按证据条列。',
      'sc.p1s2': '<strong>双源对照：</strong>交接说明第 6 行（SENT + RETURNED）与脚本第 13/16 行（仅 SENT）各自带出处并存。',
      'sc.p1s3': '<strong>冲突挂载：</strong>自动挂起 <code>count_conflict</code> 问题卡并关联到受影响字段与血缘边。',
      'sc.p1s4': '<strong>确认后锁定：</strong>业务拍板后写回知识并标为 <code>[人工确认|锁定]</code>，后续更新不覆写。',
      'sc.p2Role': '数据研发 · 脚本迭代',
      'sc.p2Quote': '“把新版 rebuild_snapshot_v2.sql 追加进现有知识库，帮我看影响了哪些表和说明。”',
      'sc.p2Foot': '重复材料按 SHA-256 指纹识别后直接跳过，新版本精准进入增量流程。',
      'sc.p2Heading': '局部增量追加，不推倒重跑整库',
      'sc.p2s1': '<strong>指纹对齐：</strong>只解析本批新材料，自动对齐已有逻辑节点与物理别名。',
      'sc.p2s2': '<strong>标出影响范围：</strong><code>v2</code> 替代 <code>v1</code> 并新增工作日历过滤后，自动标出受影响的结果表与跳变风险。',
      'sc.p2s3': '<strong>提案审阅门禁：</strong>涉及已锁定结论的改动进入待审提案，经人核对差异指纹后发布。',
      'sc.p2s4': '<strong>对象版本历史：</strong>随时查看对象修改记录、旧版内容及相邻版本 diff。',
      'sc.p3Role': '项目负责人 · 接收交接包',
      'sc.p3Quote': '“基于这个目录的 SQL、DDL 和交接文档建一份领域知识库，梳理数据对象、加工链路与口径问题。”',
      'sc.p3Foot': '无需提前手工整理关系表，也不用开放任何生产数据库账号。',
      'sc.p3Heading': '给出离线材料包，由 L1 主持建库闭环',
      'sc.p3s1': '<strong>扫描与指纹留存：</strong>离线盘点文档/SQL/表格，生成只读原件快照。',
      'sc.p3s2': '<strong>Schema 对齐确认：</strong>疑似同构或迁移的 Schema 先由人决定是否合并，不私自猜测。',
      'sc.p3s3': '<strong>分片并发整理：</strong>按业务关联与工作量切分，L1 派发子代理并发加工并逐份审阅。',
      'sc.p3s4': '<strong>交付即用：</strong>分步装配发布后通过 <code>db_kb_sync</code> 冷加载，立即可问、可看、可追查。',

      'qs.eyebrow': '09 / Quick Start',
      'qs.title': '几条命令，在本地跑起工作台与合成 Demo',
      'qs.lead': '需要 Python 3.11+（已在 Windows / Python 3.13 验证）。运行已构建的前端工作台不需要安装 Node.js；离线回归测试默认断网、零真实 LLM 调用。',
      'qs.tab1': '安装与自检',
      'qs.tab2': '启动工作台',
      'qs.tab3': '离线测试',
      'qs.tab4': '校验合成 Demo',
      'qs.copy': '复制命令',
      'qs.copied': '已复制 ✓',
      'qs.box1Title': '配置与模型分离',
      'qs.box1Desc': '复制 <code>config.example.yaml</code> 与 <code>.env.example</code> 后填入模型凭据即可；建库任务使用独立的 <code>catalog_generation_llm</code> 命名角色，与日常问答解耦。',
      'qs.box2Title': '内置离线合成 Demo 与前端产物',
      'qs.box2i1': '<code>docs/examples/material_driven_kb_v2/</code>：v0.2 仓库发运日报三类资产与冲突/版本演进 Demo。',
      'qs.box2i2': '<code>web/static/</code>：已构建好的 React 19 前端产物，FastAPI 直接托管，开箱即用。',
      'qs.box3Title': '清晰的数据与隐私边界',
      'qs.box3Desc': '<code>runs/</code>、<code>data/</code>、日志与本地配置文件均留在本地工作机，不纳入 Git；所有脚本仅静态阅读分析，默认永不连接生产库执行。',

      'footer.tagline': '让数据知识从一次性交接，走向持续可用。',
      'footer.repo': 'GitHub 仓库'
    },

    en: {
      'brand.tag': 'Evidence-First',
      'nav.why': 'Why',
      'nav.demo': 'Live Demo',
      'nav.arch': 'Architecture',
      'nav.workflow': 'Pipeline',
      'nav.roadmap': 'Roadmap',
      'nav.faq': 'FAQ',
      'nav.scenarios': 'Scenarios',
      'nav.quickstart': 'Quick Start',
      'nav.repoBtn': 'Get Started',
      'nav.repoGithub': 'GitHub',

      'hero.pill': 'Lightweight L1 Host · Managed Subagents · Evidence-Backed Graph',
      'hero.title': 'Turn scattered SQL and handover docs<br>into a <span class="hl">living, verifiable</span> knowledge map.',
      'hero.lead': 'DB-KB Agent ingests offline SQL, DDL, maintenance scripts, and handover documents—orchestrating parallel agents and human review gates to deliver a domain-centric knowledge base with 4-state provenance, interactive lineage, and incremental updates.',
      'hero.ctaPrimary': 'Explore Interactive Map →',
      'hero.ctaSecondary': 'Quick Start Locally',
      'hero.trust1': 'Offline read-only, zero prod DB access',
      'hero.trust2': 'Line-level citations for every claim',
      'hero.trust3': 'Incremental append & object history',
      'hero.ev1': 'Handover requires dispatch count to include SENT & RETURNED',
      'hero.ev2': 'SQL v1/v2 filters status = \'SENT\' only → auto-raises conflict card',

      'pillars.p1Unit': 'First-Class Assets',
      'pillars.p1Title': 'Nodes · Edges · Texts',
      'pillars.p1Desc': 'A unified logical model from which domains, lineage subgraphs, views, and impact reports are derived.',
      'pillars.p2Unit': 'Provenance States',
      'pillars.p2Title': 'Fact · Inferred · Pending · Locked',
      'pillars.p2Desc': 'Explicit trust markers on every statement. Unknowns stay visibly open; confirmed rules are write-locked.',
      'pillars.p3Unit': 'Dual-Mounted Tools',
      'pillars.p3Title': 'Shared by L1 & Subagents',
      'pillars.p3Desc': 'Registered once via PluginRegistry for main & subagent contexts—no heavy local vector database needed.',
      'pillars.p4Unit': 'Prod Connections',
      'pillars.p4Title': 'Offline-First & Content-Addressed',
      'pillars.p4Desc': 'Scripts remain marked unexecuted with SHA-256 fingerprints. Materials stay local; feedback flows back asynchronously.',

      'why.eyebrow': '01 / Why DB-KB Agent',
      'why.title': 'Move beyond ephemeral chat prompts to durable knowledge assets',
      'why.lead': 'Pasting files into a chat box answers one question once. DB-KB Agent front-loads deep reading into structured, content-addressed knowledge so teams share instant answers, lineage, and change history.',
      'why.beforeLabel': 'The Challenge',
      'why.c1Before': 'Metric definitions sit in docs, real filters live in SQL, schemas live in DDL—never side-by-side until reconciliation breaks.',
      'why.c1Title': 'Cross-Source Synthesis Exposes Conflicts',
      'why.c1After': 'Anchors handover notes, DDL, and script versions onto the same logical fields and lineage edges, surfacing contradictions as explicit issue cards.',
      'why.c2Before': 'General-purpose chat AI sounds fluent without citations and guesses defaults when materials omit timezone or boundary rules.',
      'why.c2Title': '4-State Provenance & Honest Boundaries',
      'why.c2After': 'Every statement is tagged as Fact, Inferred, Pending, or Human-Locked with exact line citations. Missing evidence stays explicitly unknown.',
      'why.c3Before': 'Tribal knowledge walks out the door; every new teammate re-reads dozens of scripts from scratch.',
      'why.c3Title': 'Build Once, Query Everywhere',
      'why.c3After': 'Disk files are authoritative truth, loaded into a shared KBWorkspace memory projection powering Chat, Topology Studio, and Markdown views.',
      'why.c4Before': 'Silent script upgrades cause KPI jumps; rebuilding docs risks overwriting business rules humans already signed off.',
      'why.c4Title': 'Incremental Append, Write Locks & Diffs',
      'why.c4After': 'New files append locally via SHA-256 fingerprints, flag affected assets without touching locked conclusions, and keep object-level version history.',
      'why.noteGrepRag': '<strong>Compared with read-only <code>grep</code>-style agent exploration or traditional chunked RAG</strong>: in data-generation and ETL analysis workflows, preserving logical entities, directed cross-script lineage, and pipeline boundaries yields <strong>markedly stronger end-to-end comprehension of upstream/downstream dependencies and full processing flows</strong>.',

      'prov.eyebrow': '02 / Four-State Provenance',
      'prov.title': 'Make the epistemic status of every claim unmistakable',
      'prov.lead': 'In analytics, data engineering, and finance, knowing exactly what lacks evidence is far more valuable than a fluent but ungrounded answer.',
      'prov.s1Tag': '[Fact | Source]',
      'prov.s1Title': 'Directly Stated in Source',
      'prov.s1Desc': 'Backed by handover docs, DDL, or SQL with SHA-256 version IDs and exact line numbers or spreadsheet cells.',
      'prov.s1Ex': 'e.g. <code>rebuild_v1.sql:L13</code> filters <code>status = \'SENT\'</code> only',
      'prov.s2Tag': '[Inferred | Source]',
      'prov.s2Title': 'Derived from Multiple Clues',
      'prov.s2Desc': 'Synthesized from JOIN keys, naming, or schema patterns with explicit basis tags (e.g. <code>inferred_from_join</code>).',
      'prov.s2Ex': 'e.g. <code>warehouse_calendar</code> inferred from v2 JOIN; cardinality marked <code>unknown</code>',
      'prov.s3Tag': '[Pending #QID]',
      'prov.s3Title': 'Open Gaps & Conflicts',
      'prov.s3Desc': 'When evidence is missing or contradictory, open issue cards mount onto affected fields and edges for human review.',
      'prov.s3Ex': 'e.g. <code>timezone_unknown</code> (omitted timezone) & <code>count_conflict</code>',
      'prov.s4Tag': '[Human Confirmed | Locked]',
      'prov.s4Title': 'Write-Locked Decisions',
      'prov.s4Desc': 'Human-verified rules carry write locks; future appends touching locked assets generate reviewable diff proposals instead of overwriting.',
      'prov.s4Ex': 'Safeguard: fingerprint-verified review proposals & automatic object history',

      'demo.eyebrow': '03 / Interactive Synthetic Demo',
      'demo.title': 'Inspect a Living Map: Synthetic Warehouse Dispatch Demo',
      'demo.lead': 'Every table, SQL line, and issue card below comes directly from the repo\'s 100% synthetic demo (material_driven_kb_v2). Click nodes, toggle v1/v2 scripts, or inspect open issues to jump to exact source lines.',
      'demo.topbarMeta': 'Domains: dispatch / warehouse · 3 Nodes · 3 Edges · 2 Open Issues',
      'demo.canvasHint': 'Click any table node or issue card below to inspect fields, provenance, and source lines',
      'demo.issue1Btn': 'Metric conflict: should dispatch count include RETURNED?',
      'demo.issue2Btn': 'Unknown boundary: timezone & 09:00 schedule omitted',

      'arch.eyebrow': '04 / Architecture & Asset Model',
      'arch.title': 'Minimal Single-Layer Host + Three First-Class Logical Assets',
      'arch.lead': 'Trimmed to keep only what matters: an L1 coordinator, managed concurrent subagents, and a dual-mounted plugin registry—separating deterministic guarantees from LLM reasoning.',
      'arch.l1Name': 'Interface Layer',
      'arch.l1b1Title': 'Three-Column Workbench <code>/</code>',
      'arch.l1b1Desc': 'Session tree, slash commands, collapsible thought/tool traces, live token counter, quick asset search, and confirmation inbox.',
      'arch.l1b2Title': 'Topology Studio <code>#/atlas</code>',
      'arch.l1b2Desc': 'Domain navigation, lineage DAG layout, object & field inspector, native SQL viewer, version history diffs, and "Ask about this" bridge.',
      'arch.l2Name': 'Host Kernel',
      'arch.l2b1Title': 'Single-Layer L1 (<code>L0_5_1Manager</code>)',
      'arch.l2b1Desc': 'Handles user dialogue, SOP orchestration, tool dispatch, and full review of subagent reports.',
      'arch.l2b2Title': 'Managed Subagents (<code>custom_subagent</code>)',
      'arch.l2b2Desc': 'Supports sync / batch / async execution modes with tool whitelisting and bounded task pooling.',
      'arch.l2b3Title': 'Engineering Runtime',
      'arch.l2b3Desc': 'SQLite session trees, checkpoints, context compaction, read-only startup self-checks, and structured logging.',
      'arch.connectorPlugin': '▼ core/plugin_registry.py · Dual-Mounted to Main & Subagent Registries + Prompt & Route Injection ▼',
      'arch.l3Name': 'Core Domain Modules',
      'arch.l3b1Title': '<code>catalog_builder</code> Build & Append',
      'arch.l3b1Desc': 'Offline parsing, schema prescan candidates, relation/load sharding, incremental append, and single-step <code>catalog_finalize</code>.',
      'arch.l3b2Title': '<code>db_kb</code> Query & Maintenance',
      'arch.l3b2Desc': '~20 controlled tools including <code>db_kb_search</code>, <code>db_kb_get_lineage_context</code>, <code>db_kb_inspect_script</code>, and <code>db_kb_history</code>.',
      'arch.l4Name': 'Storage & Projection',
      'arch.l4b1Title': 'File-as-Authoritative-Truth',
      'arch.l4b1Desc': '<code>kb.yaml</code>, <code>graph/nodes|edges.yaml</code>, <code>texts/</code>, versioned native <code>scripts/</code>, and SHA-256 source snapshots.',
      'arch.l4b2Title': 'Three-Tier Unified Projection',
      'arch.l4b2Desc': 'Catalog overview → Domain → Specific Asset. Static Markdown, Agent tools, and Web Atlas read from the exact same semantic projector.',
      'arch.noteOptional': '<strong>The built-in lightweight Agent Runtime is optional</strong>: the bundled <code>host/</code> (<code>L1 + custom_subagent</code>) works out of the box without lock-in. Both <code>db_kb</code> and <code>catalog_builder</code> tools, semantic projections, and HTTP routes can be <strong>partially or fully embedded into third-party Agent frameworks</strong> (such as Codex or custom enterprise orchestrators).',

      'model.c1Tag': '① Source Packaging · Evidence Base',
      'model.c1i1': 'Content-addressed via SHA-256 fingerprints; file paths are recorded as occurrences, while identity follows content hashes.',
      'model.c1i2': 'Pins every claim to exact source version & locator: SQL line spans, spreadsheet cells, heading paths, or PDF pages.',
      'model.c1i3Title': 'Per-Version Verification Status',
      'model.c1i3': 'Each script version tracks its own verification status (unexecuted / static / sample) without auto-inheriting across upgrades.',
      'model.c2Tag': '② Three First-Class Logical Assets',
      'model.c2i1': 'Tables, views, routines, and first-class pipelines with embedded field specs and upstream/result roles shared across domains.',
      'model.c2i2': 'Separates directed <code>lineage</code> (with field mappings) from <code>association</code> edges (honest <code>unknown</code> cardinality).',
      'model.c2i3': 'Holds business rules, KPI definitions, open issues, and canonical SQL scripts with verifiable <code>claims</code> and <code>links</code>.',
      'model.c3Tag': '③ Derived Intelligence & Governance',
      'model.c3i1Title': 'Logical Entity Merging',
      'model.c3i1': 'Human-approved isomorphic schemas and dated table variants merge into one logical node to reconnect broken cross-DB lineage.',
      'model.c3i2Title': 'Impact Analysis & Issue Rollup',
      'model.c3i2': 'Superseding a script automatically surfaces impacted nodes, edges, and rules alongside a catalog-wide open issue ledger.',
      'model.c3i3Title': 'Object-Level Version History',
      'model.c3i3': 'Every commit snapshots changed objects with adjacent diffs in isolated storage that degrades gracefully on error.',

      'wf.eyebrow': '05 / Build & Append Pipeline',
      'wf.title': 'Deterministic Capabilities in Plugins; Orchestration in L1 & Humans',
      'wf.lead': 'Each phase is an explicit single invocation producing a disk receipt—resumable, inspectable, and auditable. Click any step to see its responsibilities and outputs.',
      'wf.s0Title': 'Scan & Prescan',
      'wf.s0Short': 'Snapshot, parse & schema candidates',
      'wf.s1Title': 'Human Gate',
      'wf.s1Short': 'Freeze schema alignment decisions',
      'wf.s2Title': 'Prepare Shards',
      'wf.s2Short': 'Reuse snapshot, cluster by relation & load',
      'wf.s3Title': 'Parallel Dispatch',
      'wf.s3Short': 'Subagents read & return structured drafts',
      'wf.s4Title': 'Verify & Review',
      'wf.s4Short': 'M3 contract validation + L1 review',
      'wf.s5Title': 'Stepwise Finalize',
      'wf.s5Short': 'Assemble, synthesize, migrate & publish',
      'wf.s6Title': 'Sync & Append',
      'wf.s6Short': 'Cold-load Atlas & append incrementally',
      'wf.div1Title': 'Deterministic Code Owns',
      'wf.div1Desc': 'Entity IDs, SHA-256 fingerprints, citation locators, write locks, and atomic publish transactions.',
      'wf.div2Title': 'Agents Own',
      'wf.div2Desc': 'Reading materials, semantic synthesis, conflict spotting, parallel orchestration, and evidence-grounded Q&A.',
      'wf.div3Title': 'Humans Own',
      'wf.div3Desc': 'Schema equivalence/migration rulings, metric conflict resolution, and approving edits to locked knowledge.',
      'wf.deepTitle': 'Deep Dive into the Pipeline: Physical vs Logical Tables & Pipeline Nodes',
      'wf.deepDesc': 'Explore how isomorphic schemas and dated snapshots merge to stitch cross-DB lineage, and how first-class temp_pipeline nodes fold M×N hairballs into clean funnels.',
      'wf.deepBtn': 'Read Pipeline Deep Dive →',

      'rm.eyebrow': '07 / Roadmap & Engineering TODOs',
      'rm.title': 'Core Foundation Complete; Focused Tracks in Algorithms & Frontend UX',
      'rm.lead': 'The core host and delivery contract have reached baseline closure. Upcoming work advances incrementally based on real usage feedback across independent, verifiable tracks.',
      'rm.stOngoing': 'Active Track',
      'rm.stPlanned': 'Iterative',
      'rm.t1Title': 'Algorithm Track ①: Sharding & Clustering (prepare)',
      'rm.t1Desc': 'Refining structural lineage, semantic mentions, path signals, and workload estimation for balanced large-corpus sharding.',
      'rm.t1i1': 'Eliminate co-occurrence and lexicographical bias when assigning owner shards for peripheral source tables',
      'rm.t1i2': 'Quantify high-reading-load small clusters to shorten concurrent subagent tail latency',
      'rm.t1i3': 'Calibrate directory path weights so docs are not misrouted by folder naming alone',
      'rm.t1i4': 'Recalibrate clustering evaluation metrics against the macro logical graph under fixed-input single-variable tests',
      'rm.t1i5': 'Add a hard oversized-shard fallback splitter for extreme topologies (wide star fan-outs, large SCCs, shallow DAGs) when conditional cuts cannot fire',
      'rm.t1Foot': 'Principle: reproducible single-variable benchmarks; incremental appends never force full re-sharding.',
      'rm.t2Title': 'Algorithm Track ②: Post-Shard Convergence & Parsing',
      'rm.t2Desc': 'Improving cross-shard synthesis, deterministic spreadsheet parsing, and non-LLM runtime overhead without compromising provenance.',
      'rm.t2i1': 'Rule-base tabular / CSV structure parsing to preserve source links while reducing redundant LLM calls',
      'rm.t2i2': 'Trace errors layer-by-layer (Source → Extraction → Post-Shard → Query Tool → Answer) and fix at the exact loss point',
      'rm.t2i3': 'Profile and cut redundant I/O and graph recomputation during non-generative assembly and publish steps',
      'rm.t2i4': 'Validate generalization across distinct domains, tracking worst-run floors rather than cherry-picking peak scores',
      'rm.t2Foot': 'Principle: lightweight, auditable artifacts where every synthesized claim remains source-bound.',
      'rm.t3Title': 'Frontend Track: Workbench, Atlas & Review Ergonomics',
      'rm.t3Desc': 'Closing the loop between conversational Q&A, topology exploration, human review, and object history.',
      'rm.t3i1': 'Two-way sync across #/atlas, confirmation inbox, and chat (selection pass-through & post-edit jump-back)',
      'rm.t3i2': 'Separate manual user editing from agent-proposed revisions with dedicated review gates and batch triage',
      'rm.t3i3': 'Richer evidence UX: multi-citation group highlighting, inline code windows, and interactive pipeline step expansion',
      'rm.t3i4': 'Quality/impact map overlays, arbitrary-version diff comparison, answer verbosity controls, and deep-link sharing',
      'rm.t3Foot': 'Principle: UI never invents semantics—missing source knowledge always flows back to build/append.',
      'rm.t4Title': 'Host Track: Fingerprint-Bound Proposals & Artifact Reuse',
      'rm.t4Desc': 'Hardening long-horizon maintenance across restarts and enabling fine-grained resume of build intermediates.',
      'rm.t4i1': 'Persist restart-safe unique proposal IDs and verify reviewed diff fingerprints on approve/reject',
      'rm.t4i2': 'Track input versions, checksums, and review states for parse/shard/assembly artifacts for exact step resume',
      'rm.t4i3': 'Automatically highlight impacted downstream outputs when a single shard is revised',
      'rm.t4i4': 'Trim redundant host prompt probes and tool round-trips during both Q&A and build orchestration',
      'rm.t4Foot': 'Principle: strictly preserve single-layer L1 + managed subagent + dual-mounted plugin simplicity.',
      'rm.disclaimer': 'Note: Tracks reflect engineering priorities and experimental hypotheses driven by real feedback, not fixed delivery dates.',

      'faq.eyebrow': '08 / Frequently Asked Questions',
      'faq.title': 'FAQ: Positioning, Security & Engineering Boundaries',
      'faq.lead': 'Direct answers to the 7 questions data teams and technical reviewers ask most often.',
      'faq.q1': 'How is this different from just pasting SQL and docs into an LLM chat window?',
      'faq.a1': 'Chat boxes handle ad-hoc one-offs, but every new teammate or session has to re-upload files and wait for slow re-reading—and models often guess defaults when facts are missing. DB-KB Agent front-loads cross-source reading into structured, <strong>SHA-256 content-addressed assets with line-level citations</strong> so everyone queries the exact same living map instantly.',
      'faq.q2': 'Does it connect to production databases or execute my SQL scripts?',
      'faq.a2': '<strong>Never.</strong> DB-KB Agent runs strictly offline and read-only with zero production credentials. Ingested SQL is statically parsed and explicitly marked <code>unexecuted</code>. If you choose to run a probe script in an authorized environment, you can feed exported results back as offline observation evidence without letting them silently override business rules.',
      'faq.q3': 'What happens when materials omit critical details (like timezones) or contradict each other?',
      'faq.a3': 'That is the core purpose of 4-state provenance. Omitted details stay explicitly <code>[Pending #QID]</code> rather than hallucinated defaults. Contradictions between handover docs and SQL (like <code>SENT</code> vs <code>RETURNED</code>) are preserved side by side with exact line citations and mounted as open issue cards until a human owner confirms and locks the ruling.',
      'faq.q4': 'Do I have to rebuild the entire catalog when a script updates? Will human-confirmed rules get overwritten?',
      'faq.a4': 'No full rebuild required. Incremental append (<code>mode="append"</code>) skips unchanged files via SHA-256 hashes, aligns only the new batch against existing logical nodes, and lists impacted assets. Anything marked <code>[Human Confirmed | Locked]</code> is write-lock protected—updates touching locked rules route into a fingerprint-checked review proposal and record object-level version history.',
      'faq.q5': 'Real data warehouses have tons of mirrored schemas, dated tables, and temp-table chains—won\'t the graph explode?',
      'faq.a5': 'Two core mechanisms prevent graph explosion: first, assets are modeled as <strong>logical entities</strong>—human-approved isomorphic schemas and dated snapshots merge into one logical node while stitching broken cross-DB lineage; second, multi-step temporary-table chains fold into <strong>first-class <code>temp_pipeline</code> nodes</strong>, turning M×N hairballs into M→1→N funnels with on-demand step expansion. See the <a href="./pipeline.html">Pipeline Deep Dive →</a>',
      'faq.q6': 'Why is there no local vector database? How do you maintain retrieval accuracy?',
      'faq.a6': 'Database Q&A depends heavily on exact table/column names, directed lineage, and line locators—where naive vector chunking breaks SQL structure and introduces drift. DB-KB Agent combines <strong>file-as-truth storage, a shared <code>KBWorkspace</code> memory projection, and 3-tier progressive disclosure</strong> with targeted tools (<code>db_kb_search</code>, <code>db_kb_get_lineage_context</code>, <code>db_kb_inspect_script</code>) for deterministic, zero-hallucination citations.',
      'faq.q7': 'What file formats and LLMs are supported? How is local data kept out of Git?',
      'faq.a7': 'Supports SQL / DDL, maintenance and probe scripts, Markdown / Word / PDF documents, and spreadsheets. LLM providers are configured locally via <code>config.yaml</code> and <code>.env</code>, decoupling daily Q&A from dedicated <code>catalog_generation_llm</code> build roles. Raw materials, <code>runs/</code>, <code>data/</code>, and logs stay strictly local and excluded from version control.',

      'pipe.crumbHome': 'Home',
      'pipe.crumbCurrent': 'Pipeline Deep Dive',
      'pipe.heroTitle': 'Build & Evolution Pipeline:<br><span class="hl">Logical Entity Merging</span> &amp; <span class="hl">Pipeline Nodes</span>',
      'pipe.heroLead': 'Production data warehouses are packed with mirrored schemas, monthly snapshot tables, and batch scripts chaining dozens of temporary tables. Here is how DB-KB Agent uses deterministic orchestration, logical entity merging, and first-class pipeline folding to keep the knowledge graph clean, accurate, and scalable.',
      'pipe.anc1': '01 · 7-Stage Pipeline',
      'pipe.anc2': '02 · Physical vs Logical',
      'pipe.anc3': '03 · Pipeline Node Folding',
      'pipe.anc4': '04 · 3-Tier Projection',
      'pipe.s1Eyebrow': '01 / End-to-End Orchestration',
      'pipe.s1Title': '7-Stage Build & Incremental Append: Auditable & Resumable at Every Step',
      'pipe.s1Lead': 'Plugins never spawn hidden worker pools or silent retry loops. Every stage is an explicit single step triggered by host L1, writing standardized disk receipts (catalog-tool-receipt/1).',
      'pipe.tblCol1': 'Stage',
      'pipe.tblCol2': 'Owner',
      'pipe.tblCol3': 'Core Mechanism',
      'pipe.tblCol4': 'Safety & Boundary Controls',
      'pipe.roleCode': 'Deterministic Code',
      'pipe.roleHuman': 'Human Gate',
      'pipe.roleSub': 'Subagents',
      'pipe.roleL1': 'M3 + L1',
      'pipe.roleStep': 'Single-Step',
      'pipe.roleInc': 'Incremental Loop',
      'pipe.t1Mech': 'Filters materials, writes read-only snapshots & SHA-256 hashes; parses SQL outlines, docs, and spreadsheets; lists candidate isomorphic/migrated schemas.',
      'pipe.t1Bound': 'Strictly read-only with zero speculative LLM merges; explicitly pauses before clustering for human confirmation.',
      'pipe.t2Mech': 'L1 asks in plain language only about relationships omitted by materials and freezes decisions into <code>schema_decisions</code>.',
      'pipe.t2Bound': 'Matching names or columns are treated strictly as clues, never assumed equivalent.',
      'pipe.t3Mech': 'Reuses the <code>scan</code> snapshot without re-parsing; clusters by lineage affinity, mentions, and workload so every asset has one authoritative writer shard.',
      'pipe.t3Bound': 'Deterministic replay with fixed inputs and seed; outputs batch dispatch recommendations for L1.',
      'pipe.t4Mech': 'Dedicated <code>catalog_generation_llm</code> subagents perform bounded reading (primary files + on-demand line windows) and return structured drafts.',
      'pipe.t4Bound': 'Mandatory read receipts; reuses host TaskRunner pooling, timeout, and cancellation.',
      'pipe.t5Mech': 'M3 validates schemas, enums, and evidence locators; L1 reads full <code>review / note</code> reports to revise, re-dispatch, or escalate.',
      'pipe.t5Bound': 'Invalid drafts are blocked pre-commit; known gaps and boundary exceptions are preserved unfiltered.',
      'pipe.t6Mech': 'L1 explicitly invokes <code>assemble</code> → <code>synthesize</code> (cross-shard convergence) → <code>apply</code> → <code>migrate</code> (logical merge & views) → <code>publish</code>.',
      'pipe.t6Bound': 'Validated inside an isolated staging candidate and committed atomically after target fingerprint checks.',
      'pipe.t7Mech': 'Deduplicates new batches via SHA-256 and aligns against existing logical entities; runs scoped local tasks and records object-level history.',
      'pipe.t7Bound': 'Edits touching <code>[Human Confirmed | Locked]</code> assets route to fingerprint-checked review proposals.',
      'pipe.s2Eyebrow': '02 / Physical Tables vs Logical Entities',
      'pipe.s2Title': 'Physical Tables vs Logical Entities: Why Assets Must Be Logical Underneath',
      'pipe.s2Lead': 'Creating one node per physical FQN (schema.table_yyyymm) causes node explosion and broken cross-DB lineage. DB-KB Agent models all three first-class assets as logical entities with structured physical variant records.',
      'pipe.leBadTitle': 'Physical-Only Nodes: Duplicate Tables + Broken Cross-Schema Lineage',
      'pipe.leBadTag': 'Broken Chain',
      'pipe.leBadCap': 'Script A writes warehouse table stg_ops.shipment while Script B reads mart view mart_ops.shipment—combined with dated suffixes, physical lineage shatters.',
      'pipe.leGoodTitle': 'Logical Entity Merging: One Canonical Node, Stitched Lineage',
      'pipe.leGoodTag': 'Logical Truth',
      'pipe.leGoodCap': 'After human approval at Stage 02, mirrored schemas and dated snapshots collapse into one logical node with indexed physical aliases, reconnecting lineage automatically.',
      'pipe.leC1Title': 'Global Conventions in Catalog Meta',
      'pipe.leC1Desc': 'Top-level <code>catalog.yaml</code> <code>meta</code> explicitly records <code>schema_equivalences</code> and <code>time_variant_conventions</code> so both humans and agents read them on the first overview screen.',
      'pipe.leC2Title': 'Human-Approved Merges Only',
      'pipe.leC2Desc': 'Stage 01 surfaces candidate matches by short name and schema structure, then pauses; only human-approved rulings enter frozen <code>schema_decisions</code>, preventing false merges.',
      'pipe.leC3Title': 'Logical Nodes, Edges & Script Chains',
      'pipe.leC3Desc': 'Duplicate cross-schema or periodic edges collapse into one logical <code>ObjectRelationEdge</code>, while recurring monthly/weekly SQL variants fold into a single versioned <code>TextAsset</code>.',
      'pipe.s3Eyebrow': '03 / First-Class Pipeline Node',
      'pipe.s3Title': 'Pipeline Node Folding: Turning Temp-Table Mazes into Expandable Nodes',
      'pipe.s3Lead': 'Complex batch jobs route M source tables through dozens of intermediate temp tables to produce N targets. DB-KB Agent folds temp chains into first-class temp_pipeline nodes—clean at macro scale, expandable on demand.',
      'pipe.pnBadTitle': 'Naive Multi-Hop Compression: M × N Biclique Hairball',
      'pipe.pnBadCap': 'Direct path compression spawns M × N synthetic multi-hop edges—tangling graph layouts and forcing subagents to repeat identical processing summaries dozens of times.',
      'pipe.pnGoodTitle': 'First-Class Pipeline Node: M → 1 → N Funnel + On-Demand Subgraph',
      'pipe.pnGoodCap': 'Connected internal temp tables collapse into one temp_pipeline node: edge count drops from M×N to M+N, logic is documented once, and internal steps live in a paginated subgraph.',
      'pipe.pnC1Title': 'Direct 1-Hop vs Multi-Hop Decoupling',
      'pipe.pnC1Desc': 'Direct 1-hop SQL transitions retain detailed edge summaries and field mappings, while multi-temp-table funnels decouple into pipeline nodes capturing end-to-end orchestration semantics.',
      'pipe.pnC2Title': 'Macro Default + Paginated Micro Drill-Down',
      'pipe.pnC2Desc': '<code>#/atlas</code> layouts and impact analysis run on the macro graph (logical tables + <code>temp_pipeline</code>); when debugging internals, <code>pipeline_subgraph/1</code> expands steps and field traces on demand.',
      'pipe.pnC3Title': 'Bound to Canonical Host Script',
      'pipe.pnC3Desc': 'Pipeline nodes hold structured I/O boundaries and a <code>host_script_text_id</code> pointer without duplicating long SQL; script upgrades trace downstream impact cleanly through the pipeline.',
      'pipe.s4Eyebrow': '04 / Three-Tier Unified Projection',
      'pipe.s4Title': 'One Semantic Projector for Static Docs, Agent Tools & Web Atlas',
      'pipe.s4Lead': 'To prevent million-character truncation dumps and hash-ID blind lookups, logical tables and pipeline nodes expose progressive 3-tier disclosure with symmetric read/write tools.',
      'pipe.pCol1': 'Tier',
      'pipe.pCol2': 'Static Views (views/)',
      'pipe.pCol3': 'Agent Read / Mutate Tools',
      'pipe.pCol4': 'Disclosure Scope & Purpose',
      'pipe.pR1Tier': '① Catalog Global',
      'pipe.pR1Desc': 'Global conventions (schema equivalences, time variants, open issues entry) + domain overviews and core anchor tables.',
      'pipe.pR2Tier': '② Business Domain',
      'pipe.pR2Desc': 'Domain summary + compact micro-cards grouped by Result / Pipeline / Intermediate / Upstream with named direct neighbors.',
      'pipe.pR3Tier': '③ Specific Logical Asset',
      'pipe.pR3Desc': 'Definition-first layout, schema/time variant list, compact field table, pipeline I/O boundaries, and line-span provenance; write-lock protected.',
      'pipe.pR4Tier': 'Higher-Order Query',
      'pipe.pR4Desc': 'Paginated cross-asset search, version-aware lineage context, line-window SQL inspection, and object history diffs.',
      'pipe.ctaTitle': 'Want to see 4-state provenance and lineage in action?',
      'pipe.ctaDesc': 'Head back to the interactive warehouse dispatch sandbox, or explore our Roadmap & FAQ.',
      'pipe.ctaBtn1': 'Try Interactive Sandbox →',
      'pipe.ctaBtn2': 'View Roadmap & FAQ',

      'sc.eyebrow': '06 / Real-World Scenarios',
      'sc.title': 'How Every Role Uses the Knowledge Map Day to Day',
      'sc.lead': 'Heavy material synthesis runs once during build or append. Daily work flows seamlessly between conversational Q&A and the interactive topology map.',
      'sc.t0': 'Onboarding',
      'sc.t1': 'Metric Audit',
      'sc.t2': 'Script Upgrade',
      'sc.t3': 'Cold-Start Build',
      'sc.p0Role': 'Data Analyst · Week One',
      'sc.p0Quote': '“Which upstream tables feed the dispatch report, and how is ops.daily_dispatch computed?”',
      'sc.p0Foot': 'Or select any object directly in #/atlas and click "Ask about this" to open chat with context.',
      'sc.p0Heading': 'Enter by Business Domain, Grasp the System Fast',
      'sc.p0s1': '<strong>Visual Lineage:</strong> Inspect upstream sources, reference dimensions, and result tables left-to-right in the <code>dispatch</code> domain.',
      'sc.p0s2': '<strong>Fields & Scripts:</strong> Click a table to view column semantics alongside its <code>rebuild_daily</code> v1/v2 scripts.',
      'sc.p0s3': '<strong>Clickable Citations:</strong> Every citation in chat navigates directly to the underlying asset and source line.',
      'sc.p0s4': '<strong>Spot Pitfalls Early:</strong> Open timezone and schedule unknowns appear upfront instead of surprising you later.',
      'sc.p1Role': 'Business / KPI Owner',
      'sc.p1Quote': '“Does dispatch count include RETURNED orders? Do the handover doc and SQL actually agree?”',
      'sc.p1Foot': 'No more digging through old chat threads or relying on verbal memory.',
      'sc.p1Heading': 'Put Business Intent and SQL Reality Side by Side',
      'sc.p1s1': '<strong>Open the Metric Asset:</strong> View <code>dispatch_count</code> with every claim itemized by evidence.',
      'sc.p1s2': '<strong>Dual Citations:</strong> Handover line 6 (SENT + RETURNED) and SQL lines 13/16 (SENT only) coexist transparently.',
      'sc.p1s3': '<strong>Mounted Conflict:</strong> <code>count_conflict</code> links directly to the affected status field and lineage edges.',
      'sc.p1s4': '<strong>Confirm & Lock:</strong> Once decided, write back and mark as <code>[Human Confirmed | Locked]</code> against future overwrites.',
      'sc.p2Role': 'Data Engineer · Release Update',
      'sc.p2Quote': '“Append rebuild_snapshot_v2.sql to our catalog and show which tables and definitions are impacted.”',
      'sc.p2Foot': 'Unchanged files skip instantly via SHA-256 fingerprint matching; new versions trigger scoped append.',
      'sc.p2Heading': 'Scoped Incremental Updates Without Full Rebuilds',
      'sc.p2s1': '<strong>Fingerprint Alignment:</strong> Parses only the new batch and aligns against existing logical entities.',
      'sc.p2s2': '<strong>Impact Surface:</strong> Superseding <code>v1</code> with <code>v2</code> (workday filter) flags historical count-jump risks on the result table.',
      'sc.p2s3': '<strong>Lock Review Gate:</strong> Any edit touching locked knowledge routes to a fingerprint-checked human proposal.',
      'sc.p2s4': '<strong>Object History:</strong> Inspect prior snapshots and adjacent version diffs right from the object panel.',
      'sc.p3Role': 'Tech Lead · Handover Package',
      'sc.p3Quote': '“Build a domain knowledge base from this folder of SQL, DDL, and docs—focusing on objects, lineage, and open gaps.”',
      'sc.p3Foot': 'No manual relationship spreadsheets required, and zero production DB credentials needed.',
      'sc.p3Heading': 'Hand Over Offline Materials; L1 Orchestrates the Build',
      'sc.p3s1': '<strong>Read-Only Scan:</strong> Inventories SQL, docs, and spreadsheets while preserving SHA-256 snapshots.',
      'sc.p3s2': '<strong>Schema Prescan Gate:</strong> Candidate isomorphic/migrated schemas pause for explicit human approval.',
      'sc.p3s3': '<strong>Sharded Execution:</strong> Clusters by business affinity and load; L1 dispatches subagents and reviews every shard.',
      'sc.p3s4': '<strong>Ready to Explore:</strong> Publish atomically and cold-load with <code>db_kb_sync</code> into Workbench & Atlas.',

      'qs.eyebrow': '09 / Quick Start',
      'qs.title': 'Run the Workbench & Synthetic Demo Locally in Minutes',
      'qs.lead': 'Requires Python 3.11+ (verified on Windows / Python 3.13). Running the pre-built WebUI requires no Node.js; offline tests block network calls with zero LLM usage.',
      'qs.tab1': 'Install & Check',
      'qs.tab2': 'Launch WebUI',
      'qs.tab3': 'Offline Tests',
      'qs.tab4': 'Verify Demo',
      'qs.copy': 'Copy',
      'qs.copied': 'Copied ✓',
      'qs.box1Title': 'Decoupled Model Configuration',
      'qs.box1Desc': 'Copy <code>config.example.yaml</code> and <code>.env.example</code> and add your API keys. Build generation uses a dedicated <code>catalog_generation_llm</code> role separate from daily chat.',
      'qs.box2Title': 'Built-In Synthetic Demo & Pre-Built UI',
      'qs.box2i1': '<code>docs/examples/material_driven_kb_v2/</code>: Pure synthetic warehouse dispatch KB demonstrating assets, conflicts, and v1→v2 evolution.',
      'qs.box2i2': '<code>web/static/</code>: Pre-built React 19 bundle served directly by FastAPI out of the box.',
      'qs.box3Title': 'Strict Local Data Boundary',
      'qs.box3Desc': '<code>runs/</code>, <code>data/</code>, logs, and local configs stay on your machine out of Git. Scripts are statically analyzed only and never executed against production.',

      'footer.tagline': 'From one-off handovers to living, trustworthy data knowledge.',
      'footer.repo': 'GitHub Repository'
    }
  };

  /* ==================== SYNTHETIC DEMO DATA (material_driven_kb_v2) ==================== */
  const SOURCE_FILES = {
    handover: {
      name: 'handover.md',
      meta: {
        zh: '来源版本 src_handover · 纯合成设计素材',
        en: 'Source src_handover · 100% synthetic material'
      },
      lines: [
        '# 合成交接说明：仓库发运日报',
        '',
        '本文件为虚构设计素材，不描述任何真实环境。',
        '',
        '业务希望按发运日和仓库查看发运量。',
        '业务说明要求发运量包含 SENT（已发运）和 RETURNED（已退回）两类订单。',
        '交接说明计划每天 09:00 更新前一日的日报，但未提供实际调度配置或执行日志。',
        '维护程序使用 rebuild_snapshot.sql，先删除目标日快照，再重新汇总写入。',
        'probe_status.sql 用于查看指定发运时间范围内各状态的数量，辅助核对统计口径。',
        '脚本采用 PostgreSQL 风格 SQL；冒号参数需要由调用端绑定，未附调用程序。',
        '日期所属时区、生产连接和运行权限未提供。'
      ]
    },
    v1: {
      name: 'rebuild_snapshot_v1.sql',
      meta: {
        zh: '脚本版本 rebuild_v1 · 状态: unexecuted（未执行）',
        en: 'Script rebuild_v1 · status: unexecuted'
      },
      lines: [
        '-- 合成设计素材；未执行。:snapshot_day 需要由调用端绑定。',
        'DELETE FROM ops.daily_dispatch',
        'WHERE snapshot_day = CAST(:snapshot_day AS DATE);',
        '',
        'INSERT INTO ops.daily_dispatch (snapshot_day, warehouse_id, dispatch_count)',
        'SELECT',
        '    CAST(:snapshot_day AS DATE),',
        '    warehouse_id,',
        '    COUNT(*)',
        'FROM ops.shipment',
        'WHERE shipped_at >= CAST(:snapshot_day AS DATE)',
        '  AND shipped_at < CAST(:snapshot_day AS DATE) + INTERVAL \'1 day\'',
        '  AND status = \'SENT\'',
        'GROUP BY warehouse_id;'
      ]
    },
    v2: {
      name: 'rebuild_snapshot_v2.sql',
      meta: {
        zh: '脚本版本 rebuild_v2 (supersedes v1) · 状态: unexecuted（未执行）',
        en: 'Script rebuild_v2 (supersedes v1) · status: unexecuted'
      },
      lines: [
        '-- 合成设计素材；未执行。:snapshot_day 需要由调用端绑定。',
        'DELETE FROM ops.daily_dispatch',
        'WHERE snapshot_day = CAST(:snapshot_day AS DATE);',
        '',
        'INSERT INTO ops.daily_dispatch (snapshot_day, warehouse_id, dispatch_count)',
        'SELECT',
        '    CAST(:snapshot_day AS DATE),',
        '    s.warehouse_id,',
        '    COUNT(*)',
        'FROM ops.shipment s',
        'JOIN ops.warehouse_calendar c',
        '  ON s.warehouse_id = c.warehouse_id',
        ' AND c.calendar_day = CAST(:snapshot_day AS DATE)',
        'WHERE s.shipped_at >= CAST(:snapshot_day AS DATE)',
        '  AND s.shipped_at < CAST(:snapshot_day AS DATE) + INTERVAL \'1 day\'',
        '  AND s.status = \'SENT\'',
        '  AND c.is_workday = TRUE',
        'GROUP BY s.warehouse_id;'
      ]
    }
  };

  const DEMO_ITEMS = {
    node_daily_dispatch: {
      fqn: 'ops.daily_dispatch',
      stage: { zh: '结果表 · RESULT', en: 'RESULT TABLE' },
      basisClass: 'st-locked',
      basisLabel: { zh: '[人工核验 | verified]', en: '[verified]' },
      title: { zh: '仓库发运日报结果表', en: 'Daily Warehouse Dispatch Result' },
      desc: {
        zh: '按统计日期与仓库维度汇总的发运单量日报结果表，支撑仓储运营日常监控看板。',
        en: 'Daily dispatch volume aggregated by snapshot day and warehouse, feeding operations dashboards.'
      },
      alertByVersion: {
        v1: {
          conflict: false,
          zh: '当前查看 v1：仅由 ops.shipment 直接聚合写入，未做工作日过滤；但 status 过滤口径仍与交接说明存在冲突。',
          en: 'Viewing v1: aggregates directly from ops.shipment with no workday filter; status filter still conflicts with handover.'
        },
        v2: {
          conflict: false,
          zh: '⚠ 版本演进影响（v1 → v2）：v2 新增关联 ops.warehouse_calendar 并限定 c.is_workday = TRUE，历史重算前后非工作日发运量存在口径跳变风险。',
          en: '⚠ Version Impact (v1 → v2): v2 adds INNER JOIN ops.warehouse_calendar with c.is_workday = TRUE—historical reruns may drop non-workday counts.'
        }
      },
      fields: [
        {
          name: 'snapshot_day', type: 'DATE · PK', basis: 'st-fact',
          basisText: { zh: '[事实]', en: '[Fact]' },
          note: { zh: '日报统计日期分区键，受上游 shipped_at 时区未知约束。', en: 'Daily partition key; affected by unknown upstream timezone.' }
        },
        {
          name: 'warehouse_id', type: 'VARCHAR(32) · PK', basis: 'st-fact',
          basisText: { zh: '[事实]', en: '[Fact]' },
          note: { zh: '仓库维度编码，与源表及日历表直传映射。', en: 'Warehouse dimension key mapped directly from upstream.' }
        },
        {
          name: 'dispatch_count', type: 'BIGINT · METRIC', basis: 'st-conflict',
          basisText: { zh: '[口径冲突 #Q1]', en: '[Conflict #Q1]' },
          note: { zh: '核心产出指标；交接说明要求含 RETURNED，脚本仅计 SENT。', en: 'Core KPI; handover expects RETURNED, SQL counts SENT only.' }
        }
      ],
      citations: [
        { label: 'rebuild_v2.sql:L11-17', file: 'v2', lines: [11, 12, 13, 16, 17], warn: false },
        { label: 'rebuild_v1.sql:L5-13', file: 'v1', lines: [5, 10, 13], warn: false },
        { label: 'handover.md:L6', file: 'handover', lines: [6], warn: true }
      ],
      defaultCiteIndex: 0
    },

    node_shipment: {
      fqn: 'ops.shipment',
      stage: { zh: '上游源表 · UPSTREAM', en: 'UPSTREAM SOURCE' },
      basisClass: 'st-fact',
      basisLabel: { zh: '[事实 | direct]', en: '[Fact | direct]' },
      title: { zh: '发运单明细表', en: 'Shipment Detail Table' },
      desc: {
        zh: '记录仓库发运作业明细流水，每条记录对应一张发运单，覆盖待发运、已发运、已退回及已取消状态。',
        en: 'Transactional shipment ledger covering PENDING, SENT, RETURNED, and CANCELLED order lifecycles.'
      },
      alertByVersion: {
        v1: {
          conflict: true,
          zh: '挂载两条开放问题：status 存在文档/脚本口径冲突（#Q1），shipped_at 缺少时区说明（#Q2）。',
          en: 'Two open issues mounted: status metric conflict (#Q1) and omitted timezone on shipped_at (#Q2).'
        },
        v2: {
          conflict: true,
          zh: '挂载两条开放问题：status 存在文档/脚本口径冲突（#Q1），shipped_at 缺少时区说明（#Q2）。',
          en: 'Two open issues mounted: status metric conflict (#Q1) and omitted timezone on shipped_at (#Q2).'
        }
      },
      fields: [
        {
          name: 'shipment_id', type: 'BIGINT · PK', basis: 'st-locked',
          basisText: { zh: '[核验]', en: '[Verified]' },
          note: { zh: '发运单全局唯一主键，明细去重与单据粒度基准。', en: 'Global primary key for deduplication and order-grain counts.' }
        },
        {
          name: 'shipped_at', type: 'TIMESTAMP', basis: 'st-pending',
          basisText: { zh: '[待确认 #Q2]', en: '[Pending #Q2]' },
          note: { zh: '材料未说明时区（timezone: unknown），无法确认跨日边界切分。', en: 'Timezone omitted (unknown); day-boundary cutoff unconfirmed.' }
        },
        {
          name: 'status', type: 'VARCHAR(20)', basis: 'st-conflict',
          basisText: { zh: '[口径冲突 #Q1]', en: '[Conflict #Q1]' },
          note: { zh: '枚举 PENDING / SENT / RETURNED / CANCELLED；筛选口径待业务确认。', en: 'Values PENDING/SENT/RETURNED/CANCELLED; filter rule disputed.' }
        }
      ],
      citations: [
        { label: 'handover.md:L6', file: 'handover', lines: [6], warn: true },
        { label: 'handover.md:L11', file: 'handover', lines: [11], warn: true },
        { label: 'rebuild_v2.sql:L14-16', file: 'v2', lines: [14, 15, 16], warn: false }
      ],
      defaultCiteIndex: 0
    },

    node_warehouse_calendar: {
      fqn: 'ops.warehouse_calendar',
      stage: { zh: '参照维表 · REFERENCE', en: 'REFERENCE DIM' },
      basisClass: 'st-infer',
      basisLabel: { zh: '[推断 | inferred]', en: '[Inferred]' },
      title: { zh: '仓库工作日历表', en: 'Warehouse Workday Calendar' },
      desc: {
        zh: '维护各仓库自然日维度的营业与工作日标记；由 DDL 与 v2 脚本 JOIN 条件推断为工作日历维表。',
        en: 'Tracks per-warehouse workday flags; role inferred from DDL and v2 INNER JOIN usage.'
      },
      alertByVersion: {
        v1: {
          conflict: false,
          zh: '在 v1 脚本中尚未引入此表；切换到 rebuild_v2.sql 可查看新增的工作日过滤血缘边。',
          en: 'Not referenced in v1. Switch to rebuild_v2.sql to see the new workday-filter lineage edge.'
        },
        v2: {
          conflict: false,
          zh: 'v2 参与 INNER JOIN 过滤：若某仓库缺失日历配置，对应日期发运单会在日报中被静默剔除；关联基数无依据，诚实标为 unknown。',
          en: 'Joined via INNER JOIN in v2: missing calendar rows silently drop dispatch records. Join cardinality remains marked unknown.'
        }
      },
      fields: [
        {
          name: 'calendar_day', type: 'DATE · PK', basis: 'st-fact',
          basisText: { zh: '[事实]', en: '[Fact]' },
          note: { zh: '自然日联合主键，与 :snapshot_day 等值关联。', en: 'Calendar date PK joined against :snapshot_day.' }
        },
        {
          name: 'warehouse_id', type: 'VARCHAR(32) · PK', basis: 'st-fact',
          basisText: { zh: '[事实]', en: '[Fact]' },
          note: { zh: '仓库编码联合主键，与 ops.shipment.warehouse_id 关联。', en: 'Warehouse PK joined with ops.shipment.warehouse_id.' }
        },
        {
          name: 'is_workday', type: 'BOOLEAN', basis: 'st-infer',
          basisText: { zh: '[推断]', en: '[Inferred]' },
          note: { zh: '工作日过滤标记，v2 脚本限定仅统计 c.is_workday = TRUE。', en: 'Workday boolean flag enforced as TRUE in v2.' }
        }
      ],
      citations: [
        { label: 'rebuild_v2.sql:L11-13', file: 'v2', lines: [11, 12, 13], warn: false },
        { label: 'rebuild_v2.sql:L17', file: 'v2', lines: [17], warn: true }
      ],
      defaultCiteIndex: 0
    },

    issue_conflict: {
      fqn: 'text: count_conflict · status: open',
      stage: { zh: '开放问题卡 · ISSUE #Q1', en: 'OPEN ISSUE #Q1' },
      basisClass: 'st-conflict',
      basisLabel: { zh: '[待确认 · 口径冲突]', en: '[Pending · Conflict]' },
      title: { zh: '发运量是否包含 RETURNED 的口径冲突', en: 'Conflict: Should Dispatch Count Include RETURNED?' },
      desc: {
        zh: '多份静态材料汇合后暴露的分歧：系统保留双方原文依据并挂载到指标与血缘边，不擅自替业务裁决，等待业务负责人确认后锁定。',
        en: 'Surfaced by cross-checking handover docs against SQL. Both sides are preserved with citations—never silently resolved without human sign-off.'
      },
      alertByVersion: {
        v1: {
          conflict: true,
          zh: '影响范围：指标 dispatch_count、字段 ops.shipment.status 以及重算血缘边（automatic_review_update: false）。',
          en: 'Impacts: dispatch_count metric, ops.shipment.status, and rebuild lineage edges (automatic_review_update: false).'
        },
        v2: {
          conflict: true,
          zh: '影响范围：指标 dispatch_count、字段 ops.shipment.status 以及 v1/v2 两条重算血缘边（automatic_review_update: false）。',
          en: 'Impacts: dispatch_count metric, ops.shipment.status, and both v1/v2 lineage edges (automatic_review_update: false).'
        }
      },
      fields: [
        {
          name: 'claim_business_scope', type: 'handover.md:L6', basis: 'st-fact',
          basisText: { zh: '[事实 | 交接]', en: '[Fact | Doc]' },
          note: { zh: '业务交接说明要求发运量包含 SENT（已发运）和 RETURNED（已退回）。', en: 'Handover specifies counting both SENT and RETURNED orders.' }
        },
        {
          name: 'claim_code_scope', type: 'v1:L13 / v2:L16', basis: 'st-fact',
          basisText: { zh: '[事实 | SQL]', en: '[Fact | SQL]' },
          note: { zh: '维护脚本 v1 与 v2 均只过滤 status = \'SENT\'，剔除了已退回订单。', en: 'Both v1 and v2 filter status = \'SENT\' only, excluding RETURNED.' }
        }
      ],
      citations: [
        { label: 'handover.md:L6', file: 'handover', lines: [6], warn: true },
        { label: 'rebuild_v1.sql:L13', file: 'v1', lines: [13], warn: true },
        { label: 'rebuild_v2.sql:L16', file: 'v2', lines: [16], warn: true }
      ],
      defaultCiteIndex: 0
    },

    issue_timezone: {
      fqn: 'text: timezone_unknown · status: open',
      stage: { zh: '开放问题卡 · ISSUE #Q2', en: 'OPEN ISSUE #Q2' },
      basisClass: 'st-pending',
      basisLabel: { zh: '[待确认 · 诚实留白]', en: '[Pending · Honest Gap]' },
      title: { zh: '发运日期的时区与调度时点未说明', en: 'Unknown Timezone & 09:00 Schedule Cutoff' },
      desc: {
        zh: '面对“每天 09:00 更新前一日日报”，普通聊天模型常会默认猜一个东八区；DB-KB Agent 严格按证据留白，明确告知缺失信息与影响。',
        en: 'Instead of hallucinating a default timezone for the 09:00 daily job, DB-KB Agent preserves an explicit unknown card documenting the boundary risk.'
      },
      alertByVersion: {
        v1: {
          conflict: false,
          zh: '缺少时区与调度配置时，不能确认跨时区或跨日边界的统计口径；等待补材料或业务确认。',
          en: 'Without timezone or scheduler config, cross-day boundary semantics cannot be verified until materials are added.'
        },
        v2: {
          conflict: false,
          zh: '缺少时区与调度配置时，不能确认跨时区或跨日边界的统计口径；等待补材料或业务确认。',
          en: 'Without timezone or scheduler config, cross-day boundary semantics cannot be verified until materials are added.'
        }
      },
      fields: [
        {
          name: 'timezone_missing', type: 'handover.md:L7', basis: 'st-pending',
          basisText: { zh: '[缺调度证据]', en: '[No Scheduler]' },
          note: { zh: '材料仅写明计划每天 09:00 更新，未提供调度配置或执行日志。', en: 'Doc mentions 09:00 updates but omits scheduler configs and logs.' }
        },
        {
          name: 'timezone_scope_missing', type: 'handover.md:L11', basis: 'st-pending',
          basisText: { zh: '[缺时区依据]', en: '[No Timezone]' },
          note: { zh: '材料显式说明日期所属时区、生产连接与运行权限均未提供。', en: 'Doc explicitly states timezone, prod connection, and permissions are omitted.' }
        }
      ],
      citations: [
        { label: 'handover.md:L7,L11', file: 'handover', lines: [7, 11], warn: true },
        { label: 'rebuild_v2.sql:L14-15', file: 'v2', lines: [14, 15], warn: false }
      ],
      defaultCiteIndex: 0
    }
  };

  /* ==================== 7-STEP PIPELINE DETAILS ==================== */
  const PIPELINE_STEPS = [
    {
      badge: { zh: '01 · 确定性程序', en: '01 · Deterministic Code' },
      title: { zh: '离线扫描与 Schema 同构候选（scan）', en: 'Offline Scan & Schema Prescan (scan)' },
      desc: {
        zh: '只读盘点 SQL、DDL、交接文档与表格，落盘原件快照和 SHA-256 指纹；抽取 SQL 大纲与证据位置，按表名和结构列出疑似同构或迁移的 Schema 候选，在分类前主动停下等待确认。',
        en: 'Inventories SQL, DDL, docs, and spreadsheets read-only with SHA-256 snapshots; extracts SQL outlines and evidence locators, surfacing candidate isomorphic/migrated schemas before clustering.'
      },
      artifacts: ['parse_snapshot.json', 'schema_candidates.json', 'catalog-tool-receipt/1']
    },
    {
      badge: { zh: '02 · 人工决策门', en: '02 · Human Decision Gate' },
      title: { zh: 'Schema 对齐人工确认与决定冻结', en: 'Human Schema Confirmation & Freeze' },
      desc: {
        zh: '同名或结构相似只是技术线索，是否业务等价由人决定。L1 用自然语言仅询问材料未写明的业务关系，收集确认后冻结为 schema_decisions，避免后续错并血缘。',
        en: 'Similar names or structures are only clues—business equivalence is a human call. L1 asks only what materials omit and freezes approved rulings into schema_decisions.'
      },
      artifacts: ['schema_decisions.json', 'frozen_identity_map']
    },
    {
      badge: { zh: '03 · 确定性程序', en: '03 · Deterministic Code' },
      title: { zh: '复用快照、关联聚类与分片派包（prepare）', en: 'Snapshot Reuse & Sharded Packaging (prepare)' },
      desc: {
        zh: '直接复用 scan 解析快照不重复解析；结合血缘结构、语义与工作量将材料聚类成若干分片，保证每个资产拥有唯一写入主责分片，并生成主任务书与每片受控提示词。',
        en: 'Reuses the scan snapshot without re-parsing; clusters materials by lineage affinity and workload so every asset has one authoritative writer shard, generating MASTER_TASK and shard prompts.'
      },
      artifacts: ['MASTER_TASK.md', 'shards/shard_*/prompt.md', 'batch_plan.json']
    },
    {
      badge: { zh: '04 · 并发子代理', en: '04 · Concurrent Subagents' },
      title: { zh: 'L1 派发子代理受控并发加工（dispatch）', en: 'L1 Dispatches Managed Subagents (dispatch)' },
      desc: {
        zh: '主控 L1 经标准 custom_subagent 分批派发任务；子代理按任务书受控阅读主材料与按需材料，留下读取回执，结构化回传节点、关系边、文本草稿与审阅备注。',
        en: 'L1 dispatches batches via standard custom_subagent. Workers read primary and on-demand files within bounded windows, emitting read receipts and structured asset drafts.'
      },
      artifacts: ['shard_delivery.yaml', 'read_receipts.json', 'review.md / note.md']
    },
    {
      badge: { zh: '05 · 校验 + L1 审阅', en: '05 · Contract Check + L1 Review' },
      title: { zh: 'M3 契约校验与 L1 完整报告审阅（review）', en: 'M3 Validation & Full L1 Review (review)' },
      desc: {
        zh: '先由确定性 M3 校验字段、枚举和证据定位格式，不合规草稿在提交前即拦截；L1 分页阅读完整审阅报告，自主决定修订、重派分片、继续推进或向用户请示。',
        en: 'Deterministic M3 checks validate fields, enums, and evidence locators before acceptance. L1 reads full shard reports to decide whether to revise, re-dispatch, escalate, or proceed.'
      },
      artifacts: ['inspect_receipt.json', 'm3_validation_report']
    },
    {
      badge: { zh: '06 · 单阶段后处理', en: '06 · Single-Stage Finalize' },
      title: { zh: '显式单步装配、语义收敛与原子发布（finalize）', en: 'Explicit Stepwise Assemble, Synthesize & Publish' },
      desc: {
        zh: '每次调用只执行 L1 指定的一个后段动作：assemble（装配分片）→ synthesize（跨片语义收敛）→ apply（应用参数包）→ migrate（逻辑归并与三层视图）→ publish（指纹核验后原子发布）。',
        en: 'Each invocation executes one explicit stage chosen by L1: assemble → synthesize (cross-shard convergence) → apply → migrate (logical merging & 3-tier views) → atomic fingerprint-checked publish.'
      },
      artifacts: ['checks/report.md', 'views/issues.md', 'publication.json']
    },
    {
      badge: { zh: '07 · 使用与持续演进', en: '07 · Sync & Incremental Evolution' },
      title: { zh: '冷加载上线与增量追加（sync / append）', en: 'Cold-Load Sync & Scoped Append' },
      desc: {
        zh: '通过 db_kb_sync 加载为共享内存投影 KBWorkspace，立即在对话工作台与 #/atlas 知识大屏可用。后续有新脚本或说明文档时走 mode="append" 局部追加并自动记录对象版本历史。',
        en: 'Cold-load into shared KBWorkspace via db_kb_sync for instant Workbench & Atlas access. Future materials enter via mode="append" for scoped updates and automatic object version history.'
      },
      artifacts: ['KBWorkspace projection', 'object_history/', 'lock_review_proposals']
    }
  ];

  /* ==================== QUICK START COMMANDS ==================== */
  const TERM_COMMANDS = {
    install: {
      zh: `<span class="cmt"># 1. 创建虚拟环境并安装运行依赖（Python 3.11+；运行预构建前端无需 Node.js）</span>
<span class="cmd">python -m venv .venv</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt</span>

<span class="cmt"># 2. 装配独立运行目录并复制凭据模板</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\assemble.py --target .\\runtime</span>
<span class="cmd">cp configuration/.env.example runtime/.env</span>

<span class="cmt"># 3. 只读离线自检（不调用模型、不执行 SQL）</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\verify_runtime.py --runtime .\\runtime</span>`,
      en: `<span class="cmt"># 1. Create venv & install runtime deps (Python 3.11+; no Node.js needed for built UI)</span>
<span class="cmd">python -m venv .venv</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt</span>

<span class="cmt"># 2. Assemble a clean runtime directory & copy env template</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\assemble.py --target .\\runtime</span>
<span class="cmd">cp configuration/.env.example runtime/.env</span>

<span class="cmt"># 3. Offline read-only verification (0 LLM calls, 0 SQL executions)</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\verify_runtime.py --runtime .\\runtime</span>`
    },
    web: {
      zh: `<span class="cmt"># 启动 FastAPI 与预构建 React 19 工作台（加载发运合成 Demo）</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\start.py --runtime .\\runtime --demo dispatch --port 8093</span>

<span class="cmt"># 无需 API Key 仅体验界面与本地流程，可追加 --dump 替身模式：</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\start.py --runtime .\\runtime --demo dispatch --port 8093 --dump</span>

<span class="cmt"># 浏览器访问：</span>
<span class="cmt">#   http://127.0.0.1:8093/         → 三栏对话工作台</span>
<span class="cmt">#   http://127.0.0.1:8093/#/atlas  → 独立全宽知识拓扑大屏</span>`,
      en: `<span class="cmt"># Launch FastAPI + pre-built React 19 Workbench with the synthetic dispatch demo</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\start.py --runtime .\\runtime --demo dispatch --port 8093</span>

<span class="cmt"># Explore UI without API keys using dry-run prompt-dump mode:</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\start.py --runtime .\\runtime --demo dispatch --port 8093 --dump</span>

<span class="cmt"># Open in your browser:</span>
<span class="cmt">#   http://127.0.0.1:8093/         → Three-Column Agent Workbench</span>
<span class="cmt">#   http://127.0.0.1:8093/#/atlas  → Full-Width Knowledge Topology Studio</span>`
    },
    test: {
      zh: `<span class="cmt"># 安装开发与测试依赖</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe -m pip install -r requirements-dev.txt</span>

<span class="cmt"># 运行全量离线回归（隔离测试配置、阻断外网、零真实 LLM 调用）</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\run_tests.py --runtime .\\runtime</span>`,
      en: `<span class="cmt"># Install dev & test dependencies</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe -m pip install -r requirements-dev.txt</span>

<span class="cmt"># Run full offline regression suite (isolated config, network blocked, zero LLM calls)</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\run_tests.py --runtime .\\runtime</span>`
    },
    demo: {
      zh: `<span class="cmt"># 离线校验内置发运与结算两套合成 Demo 及派生视图一致性</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\verify_runtime.py --runtime .\\runtime</span>

<span class="cmt"># 切换结算合成 Demo 启动工作台</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\start.py --runtime .\\runtime --demo settlement --port 8093 --dump</span>`,
      en: `<span class="cmt"># Verify both synthetic demos (dispatch & settlement) and derived Markdown views</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\verify_runtime.py --runtime .\\runtime</span>

<span class="cmt"># Launch Workbench with the synthetic settlement demo</span>
<span class="cmd">.\\.venv\\Scripts\\python.exe tools\\start.py --runtime .\\runtime --demo settlement --port 8093 --dump</span>`
    }
  };

  /* ==================== STATE ==================== */
  const state = {
    lang: 'zh',
    version: 'v2',
    selectedItem: 'node_daily_dispatch',
    activeFile: 'v2',
    highlightedLines: [11, 12, 13, 16, 17],
    highlightWarn: false,
    activePipeStep: 0,
    activeTerm: 'install'
  };

  /* ==================== RENDERERS ==================== */
  function escapeHtml(str) {
    return str
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function applyI18n() {
    const dict = I18N[state.lang];
    const isPipelinePage = document.body.dataset.page === 'pipeline';
    document.documentElement.lang = state.lang === 'zh' ? 'zh-CN' : 'en';
    if (isPipelinePage) {
      document.title = state.lang === 'zh'
        ? 'DB-KB Agent · Pipeline 架构详解（逻辑实体与管道节点）'
        : 'DB-KB Agent · Pipeline Architecture Deep Dive';
    } else {
      document.title = state.lang === 'zh'
        ? 'DB-KB Agent · 从零散材料到可信的数据知识地图'
        : 'DB-KB Agent · Evidence-First Database Knowledge Base Agent';
    }

    document.querySelectorAll('[data-i18n]').forEach((el) => {
      const key = el.getAttribute('data-i18n');
      if (dict[key] !== undefined) el.textContent = dict[key];
    });

    document.querySelectorAll('[data-i18n-html]').forEach((el) => {
      const key = el.getAttribute('data-i18n-html');
      if (dict[key] !== undefined) el.innerHTML = dict[key];
    });

    // Update repo links if deployed on GitHub Pages or configured
    const repoUrl = resolveRepoUrl();
    const headerRepo = document.getElementById('header-repo-link');
    const footerRepo = document.getElementById('footer-repo-link');
    if (repoUrl) {
      if (headerRepo) {
        headerRepo.href = repoUrl;
        headerRepo.target = '_blank';
        headerRepo.rel = 'noopener noreferrer';
        const span = headerRepo.querySelector('span');
        if (span) span.textContent = dict['nav.repoGithub'];
      }
      if (footerRepo) {
        footerRepo.href = repoUrl;
        footerRepo.target = '_blank';
        footerRepo.rel = 'noopener noreferrer';
      }
    }

    document.querySelectorAll('.lang-btn').forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.lang === state.lang));
    });

    renderStudio();
    renderPipelineDetail();
    renderTerminal();
  }

  function renderStudio() {
    const lang = state.lang;
    const isV2 = state.version === 'v2';

    // Update version toggle buttons
    document.querySelectorAll('.ver-btn').forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.version === state.version));
    });

    // Update DAG visuals based on v1/v2
    const edgeCal = document.getElementById('edge-calendar');
    const edgeAssoc = document.getElementById('edge-assoc');
    const edgeAssocLbl = document.getElementById('edge-assoc-lbl');
    const nodeCal = document.getElementById('dag-node-calendar');
    const badgeText = document.getElementById('transform-badge-text');
    const statusPill = document.getElementById('version-status-pill');

    if (edgeCal) edgeCal.style.opacity = isV2 ? '1' : '0.14';
    if (edgeAssoc) edgeAssoc.style.opacity = isV2 ? '1' : '0.18';
    if (edgeAssocLbl) edgeAssocLbl.style.opacity = isV2 ? '1' : '0.2';
    if (nodeCal) nodeCal.classList.toggle('is-dimmed', !isV2);
    if (badgeText) badgeText.textContent = isV2 ? 'rebuild v2' : 'rebuild v1';
    if (statusPill) {
      statusPill.textContent = isV2
        ? (lang === 'zh' ? 'v2 生效 (+工作日过滤)' : 'v2 active (+workday filter)')
        : (lang === 'zh' ? 'v1 基线 (仅读取 shipment)' : 'v1 baseline (shipment only)');
    }

    // Highlight selected node or issue button
    document.querySelectorAll('.dag-node').forEach((node) => {
      node.classList.toggle('is-selected', node.dataset.select === state.selectedItem);
    });
    document.querySelectorAll('.issue-pill-btn').forEach((btn) => {
      btn.classList.toggle('is-selected', btn.dataset.select === state.selectedItem);
    });

    // Render Inspector Panel
    const item = DEMO_ITEMS[state.selectedItem] || DEMO_ITEMS.node_daily_dispatch;
    const alertObj = item.alertByVersion[state.version];
    const inspector = document.getElementById('studio-inspector');
    if (inspector) {
      const fieldsHtml = item.fields.map((f) => `
        <div class="field-item">
          <div class="field-top">
            <div><span class="field-name">${escapeHtml(f.name)}</span><span class="field-type">${escapeHtml(f.type)}</span></div>
            <span class="badge-state ${f.basis}">${escapeHtml(f.basisText[lang])}</span>
          </div>
          <div class="field-note">${escapeHtml(f.note[lang])}</div>
        </div>
      `).join('');

      const citesHtml = item.citations.map((c, idx) => {
        const isActive = c.file === state.activeFile &&
          c.lines.length === state.highlightedLines.length &&
          c.lines[0] === state.highlightedLines[0];
        return `<button type="button" class="cite-btn${isActive ? ' is-active' : ''}" data-cite-idx="${idx}">↗ ${escapeHtml(c.label)}</button>`;
      }).join('');

      inspector.innerHTML = `
        <div class="insp-header">
          <div>
            <div class="insp-fqn">${escapeHtml(item.fqn)}</div>
            <h3 class="insp-title">${escapeHtml(item.title[lang])}</h3>
          </div>
          <span class="badge-state ${item.basisClass}">${escapeHtml(item.basisLabel[lang])}</span>
        </div>
        <p class="insp-desc">${escapeHtml(item.desc[lang])}</p>
        <div class="insp-alert${alertObj.conflict ? ' is-conflict' : ''}">${escapeHtml(alertObj[lang])}</div>
        <div class="field-list">${fieldsHtml}</div>
        <div>
          <div style="font-size:11.5px;font-family:var(--font-mono);color:var(--studio-muted);margin-bottom:4px;">
            ${lang === 'zh' ? '点击证据引用，下方原文自动定位高亮：' : 'Click a citation to jump & highlight source lines below:'}
          </div>
          <div class="cite-row">${citesHtml}</div>
        </div>
      `;

      inspector.querySelectorAll('.cite-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          const c = item.citations[Number(btn.dataset.citeIdx)];
          if (!c) return;
          state.activeFile = c.file;
          state.highlightedLines = c.lines;
          state.highlightWarn = Boolean(c.warn);
          renderStudio();
        });
      });
    }

    renderCodeViewer();
  }

  function renderCodeViewer() {
    const fileObj = SOURCE_FILES[state.activeFile] || SOURCE_FILES.v2;
    const viewer = document.getElementById('code-viewer');
    const note = document.getElementById('ev-status-note');

    document.querySelectorAll('.ev-tab').forEach((tab) => {
      tab.setAttribute('aria-selected', String(tab.dataset.file === state.activeFile));
    });

    if (note) {
      note.textContent = fileObj.meta[state.lang];
    }

    if (viewer) {
      const hlSet = new Set(state.highlightedLines);
      const hlClass = state.highlightWarn ? 'is-hl-warn' : 'is-hl';
      viewer.innerHTML = fileObj.lines.map((line, i) => {
        const ln = i + 1;
        const cls = hlSet.has(ln) ? ` ${hlClass}` : '';
        return `<div class="code-line${cls}"><span class="ln">${ln}</span><span>${escapeHtml(line) || '&nbsp;'}</span></div>`;
      }).join('');
    }
  }

  function renderPipelineDetail() {
    const step = PIPELINE_STEPS[state.activePipeStep] || PIPELINE_STEPS[0];
    const lang = state.lang;
    const container = document.getElementById('pipe-detail');

    document.querySelectorAll('.pipe-step').forEach((btn) => {
      btn.setAttribute('aria-selected', String(Number(btn.dataset.step) === state.activePipeStep));
    });

    if (container) {
      const artTags = step.artifacts.map((a) => `<code>${escapeHtml(a)}</code>`).join('');
      container.innerHTML = `
        <div>
          <span class="badge-state st-fact">${escapeHtml(step.badge[lang])}</span>
          <h3>${escapeHtml(step.title[lang])}</h3>
          <p>${escapeHtml(step.desc[lang])}</p>
        </div>
        <div class="pipe-artifacts">
          <strong>${lang === 'zh' ? '关键落盘产物 / 回执' : 'Key Artifacts / Receipts'}</strong>
          <div>${artTags}</div>
        </div>
      `;
    }
  }

  function renderTerminal() {
    const termBody = document.getElementById('term-body');
    const tpl = TERM_COMMANDS[state.activeTerm] || TERM_COMMANDS.install;
    document.querySelectorAll('.term-tab').forEach((btn) => {
      btn.setAttribute('aria-selected', String(btn.dataset.term === state.activeTerm));
    });
    if (termBody) {
      termBody.innerHTML = tpl[state.lang];
    }
  }

  /* ==================== EVENT WIRING ==================== */
  function bindEvents() {
    // Language switcher
    document.querySelectorAll('.lang-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.lang = btn.dataset.lang;
        try { localStorage.setItem('dbkb_site_lang', state.lang); } catch (_) {}
        applyI18n();
      });
    });

    // Mobile menu
    const menuBtn = document.getElementById('mobile-menu-btn');
    const nav = document.getElementById('primary-nav');
    if (menuBtn && nav) {
      menuBtn.addEventListener('click', () => {
        const open = nav.classList.toggle('is-open');
        menuBtn.setAttribute('aria-expanded', String(open));
      });
      nav.querySelectorAll('a').forEach((a) => {
        a.addEventListener('click', () => {
          nav.classList.remove('is-open');
          menuBtn.setAttribute('aria-expanded', 'false');
        });
      });
    }

    // Version toggle in sandbox
    document.querySelectorAll('.ver-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.version = btn.dataset.version;
        state.activeFile = state.version;
        state.highlightedLines = state.version === 'v2' ? [11, 12, 13, 16, 17] : [10, 11, 12, 13];
        state.highlightWarn = false;
        renderStudio();
      });
    });

    // Node & issue selection in sandbox
    function selectDemoItem(id) {
      state.selectedItem = id;
      const item = DEMO_ITEMS[id];
      if (item && item.citations.length) {
        const c = item.citations[item.defaultCiteIndex || 0];
        state.activeFile = c.file;
        state.highlightedLines = c.lines;
        state.highlightWarn = Boolean(c.warn);
      }
      renderStudio();
    }

    document.querySelectorAll('.dag-node, .issue-pill-btn').forEach((el) => {
      el.addEventListener('click', () => selectDemoItem(el.dataset.select));
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          selectDemoItem(el.dataset.select);
        }
      });
    });

    // Source file tabs
    document.querySelectorAll('.ev-tab').forEach((tab) => {
      tab.addEventListener('click', () => {
        state.activeFile = tab.dataset.file;
        state.highlightedLines = state.activeFile === 'handover' ? [6, 7, 11]
          : state.activeFile === 'v1' ? [13] : [11, 16, 17];
        state.highlightWarn = state.activeFile === 'handover';
        renderCodeViewer();
      });
    });

    // Pipeline steps
    document.querySelectorAll('.pipe-step').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activePipeStep = Number(btn.dataset.step);
        renderPipelineDetail();
      });
    });

    // Scenario tabs
    const scTabs = [...document.querySelectorAll('#scenarios [role="tab"]')];
    function activateScenario(tab) {
      scTabs.forEach((t) => {
        const active = t === tab;
        t.setAttribute('aria-selected', String(active));
        t.tabIndex = active ? 0 : -1;
        const panel = document.getElementById(t.getAttribute('aria-controls'));
        if (panel) panel.hidden = !active;
      });
    }
    scTabs.forEach((tab, idx) => {
      tab.addEventListener('click', () => activateScenario(tab));
      tab.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowRight') {
          e.preventDefault();
          const next = scTabs[(idx + 1) % scTabs.length];
          activateScenario(next);
          next.focus();
        } else if (e.key === 'ArrowLeft') {
          e.preventDefault();
          const prev = scTabs[(idx + scTabs.length - 1) % scTabs.length];
          activateScenario(prev);
          prev.focus();
        }
      });
    });

    // Quick Start terminal tabs & copy
    document.querySelectorAll('.term-tab').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activeTerm = btn.dataset.term;
        renderTerminal();
      });
    });

    const copyBtn = document.getElementById('copy-cmd-btn');
    const copyLbl = document.getElementById('copy-cmd-label');
    if (copyBtn && copyLbl) {
      copyBtn.addEventListener('click', async () => {
        const termBody = document.getElementById('term-body');
        if (!termBody) return;
        const cmds = [...termBody.querySelectorAll('.cmd')].map((n) => n.textContent.trim()).join('\n');
        const textToCopy = cmds || termBody.innerText;
        try {
          await navigator.clipboard.writeText(textToCopy);
        } catch (_) {
          const ta = document.createElement('textarea');
          ta.value = textToCopy;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          document.body.removeChild(ta);
        }
        copyLbl.textContent = I18N[state.lang]['qs.copied'];
        setTimeout(() => {
          copyLbl.textContent = I18N[state.lang]['qs.copy'];
        }, 1800);
      });
    }
  }

  /* ==================== INIT ==================== */
  function init() {
    try {
      const saved = localStorage.getItem('dbkb_site_lang');
      if (saved === 'en' || saved === 'zh') state.lang = saved;
    } catch (_) {}

    const params = new URLSearchParams(window.location.search);
    const qLang = params.get('lang');
    if (qLang === 'en' || qLang === 'zh') state.lang = qLang;

    bindEvents();
    applyI18n();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
