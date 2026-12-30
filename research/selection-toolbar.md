# RenaClip：Windows 跨应用划词工具栏

**建议：自建 PySide6 工具栏，用 Windows UI Automation（UIA）读取选区。** 首版用独立热键验证，第二阶段仅在通过测试且用户允许的应用中自动弹出。工具栏出现不等于发送；不支持、敏感或结果过期时不弹、不复制、不联网。

## 能直接调用现成功能吗？

- **Windows**：[TextPattern](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-implementingtextandtextrange) 可查询控件选区；`ShowContextMenu` 只请求控件自己的上下文菜单。[Click to Do](https://learn.microsoft.com/en-us/windows/client-management/manage-click-to-do) 是用户主动启动的屏幕截图分析；[App Actions](https://learn.microsoft.com/en-us/windows/ai/app-actions/) 允许具有包标识的应用注册可供发现的动作。后两者的文档都没有承诺把任意应用原生选区自动交给 RenaClip 并显示其按钮。
- **豆包**：核对了[电脑版公开下载页](https://www.doubao.com/download/desktop)及[火山方舟对话 API](https://www.volcengine.com/docs/82379/1298454)。前者介绍产品，后者提供模型调用；本次未查到可订阅桌面划词或嵌入其工具栏的公开接口。这不证明接口不存在，也不能据此推定豆包内部使用 UIA。
- **现成库**：[selection-hook](https://github.com/0xfullex/selection-hook/blob/30c48414bbe6f233ae567791fe3616864d761f28/README.md) 是 [Node.js/Electron 原生扩展](https://registry.npmjs.org/selection-hook/2.1.2)，Windows 默认允许模拟 Ctrl+C 兜底，可设 `enableClipboard: false`。建议参考思路，不为此引入 Node；Python 可评估 [uiautomation 2.x](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows/blob/master/readme.md)，它也依赖 `comtypes`。

## 本机合成验证（不代表第三方应用兼容性）

Windows，`renaclip` 环境 Python 3.12.15、PySide6 6.12.0。独立 PowerShell 进程通过 .NET UIAutomationClient 只查询指定测试 HWND 并核对 PID；未读用户剪贴板、未发起模型或网络请求。

- 自建 `QPlainTextEdit`：`GetSelection()` → `GetText(100)` 取得预置跨行文本 18 字符，规范化空白后匹配；`GetBoundingRectangles()` 只给 **1 个矩形**。不能依赖矩形数等于行数。
- `QT_SCALE_FACTOR=1.5`、实测 Qt DPR 为 1.5 时，通过同一测试窗口的子元素分别读取 `QTextBrowser` 和 `QPlainTextEdit` 的四字符选区，两者都匹配，各返回 1 个可见矩形。仅验证单屏缩放下读取，不代表跨屏定位已验证。
- 两个未激活的 Win32 标准多行 `EDIT` 子控件分别预置跨行选区和空光标，均未取得 `TextPattern`。只代表这组设置，不代表所有 Win32 控件。
- 显示带 `WindowDoesNotAcceptFocus` 和 `WA_ShowWithoutActivating` 的 Qt Tool 按钮，前台 HWND 未变，`WS_EX_NOACTIVATE` 生效。**未测实际点击、第三方应用或 Python UIA 绑定。** 环境已有 pywin32，未装 comtypes、uiautomation、pywinauto。

## 推荐链路：触发 → 确认选区 → 显示 → 点击复核

1. **触发只是线索。** 首版沿用 [Runtime 的热键与信号路由](../interfaces/application.py#L98-L115)。自动模式在前台文档范围订阅 `UIA_Text_TextSelectionChangedEventId`；[规范要求光标移动也触发](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-implementingtextandtextrange)，[客户端文档警告事件可能漏报或退订后迟到](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-eventsforclients)。合并连续事件，拖动时等松键，键盘选区等稳定。漏报场景可选 [WH_MOUSE_LL](https://learn.microsoft.com/en-us/windows/win32/winmsg/lowlevelmouseproc) 监听拖选或双击后的松键；安装线程须有消息循环，超时可能被静默移除，回调只投递信号并放行，不读文本。
2. **定位并先判安全。** 记录[前台 HWND](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getforegroundwindow) 和请求序号；热键从焦点、鼠标从物理落点[取元素](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-obtainingelements)，仅在同一前台窗口内[有限上溯](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtreewalker-getparentelement)找 [TextPattern](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationelement-getcurrentpattern)。排除自身、密码管理器、登录支付和未知输入场景；检查焦点、命中点及候选容器，拒绝后不得改读父文档。
3. **只接受单个非空范围。** [GetSelection](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtextpattern-getselection) 可能返回 NULL、多段或仅插入点的退化范围；拒绝数量不为 1 或[首尾重合](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtextrange-compareendpoints)。再检查[选区最内层容器](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtextrange-getenclosingelement)。自动模式先只取矩形，点击时重新核对窗口、元素、范围及序号，变化即取消；然后才用 [GetText(N+1)](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtextrange-gettext) 取纯文本，拒绝空白或超限，不静默截断、不取整篇。复核非原子操作，敏感来源不靠复核放行。
4. **显示和发送解耦。** [现有技能入口](../interfaces/application.py#L159-L185)读取剪贴板；[请求流](../interfaces/application.py#L205-L210)没有 `on_delta` 时会回写剪贴板。建议新增显式文本入口，动作标明是否发给模型，结果走 [SkillPopup](../interfaces/skill_popup.py#L10-L26) 回调，复制另由用户点击。切窗、滚动、重新选择、外部点击或超时即隐藏并清理临时数据；不记正文、不持久化选区。

5. **接入 RenaChat**：点击「问 RenaChat」时才[激活聊天窗口](../interfaces/application.py#L130-L155)。建议先展示可移除的引用预览，不覆盖输入框已有内容；用户点击发送才将选区作为上下文提交。当前聊天会[保存草稿及图片](../interfaces/conversation_window.py#L419-L429)，因此临时引用不应直接塞进自动保存的草稿。

### 两条硬边界

- [IsPassword](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationelement-get_currentispassword) 只表示掩码密码，不识别所有密钥、验证码。用 [GetCurrentPropertyValueEx(..., TRUE)](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationelement-getcurrentpropertyvalueex) 忽略默认值并用 [CheckNotSupported](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomation-checknotsupported) 判未知；敏感、无法判断或访问失败一律在取正文前停止。普通权限运行，跳过提权窗口、UAC 和安全桌面；[UIAccess](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-securityoverview) 有用途、签名、安装位置和权限要求，不是通用绕过手段。
- **不自动模拟 Ctrl+C。** [SendInput](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput) 受 UIPI 限制；[控制台](https://learn.microsoft.com/en-us/windows/console/ctrl-c-and-ctrl-break-signals)可能将其当作中断。复制可涉及[多种格式、历史及云同步](https://learn.microsoft.com/en-us/windows/win32/dataxchg/clipboard-formats)，[序号](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getclipboardsequencenumber)只表明变化，延迟渲染还会推迟递增。恢复纯文本无法还原全部格式，也可能覆盖用户刚复制的内容。失败只保留用户主动复制后另行调用原技能的选项，不自动消费旧剪贴板。

### 线程、定位与不抢焦点

- **线程**：建议用 `comtypes` 直接绑定 UIAutomationCore，参考 [pywinauto 初始化](https://github.com/pywinauto/pywinauto/blob/master/pywinauto/windows/uia_defines.py#L42-L53)，先验证打包。[首次导入默认 STA](https://github.com/enthought/comtypes/blob/main/comtypes/__init__.py#L148-L158)，须在无窗口专用线程明确初始化 MTA，按[微软线程规则](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-threading)同线程订退，COM 对象留在该线程，[Qt 主线程](https://doc.qt.io/qt-6/threads-qobject.html)仅收普通数据、操作界面。[TextPattern 多为跨进程调用](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-about-text-and-textrange-patterns)，UIA2 默认[连接 2 秒](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomation2-get_connectiontimeout)、[事务 20 秒](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomation2-get_transactiontimeout)。只保留最新任务，迟到结果丢弃；界面超时不等于取消 COM，持续阻塞再隔离到可重启子进程。
- **定位**：[可见矩形](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtextrange-getboundingrectangles)可能因遮挡、滚出视口等为空；原生数组按[左、上、宽、高](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-workingwithsafearrays)分组。选离松键点最近的可见矩形，键盘用可见首块，空则不弹。[UIA 用物理坐标](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-screenscaling)，[Qt 6 用逻辑像素，Windows 默认 Per-Monitor V2，屏间可有空隙](https://doc.qt.io/qt-6/highdpi.html)。建议先按[物理锚点选屏](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-monitorfrompoint)，匹配对应 QScreen，再算 `Qt屏原点 + (物理点 − 物理屏原点) / 该屏DPR`，保留[负坐标](https://learn.microsoft.com/en-us/windows/win32/api/winuser/ns-winuser-monitorinfo)，按[可用工作区](https://doc.qt.io/qt-6/qscreen.html#availableGeometry-prop)上下翻转并限位；不要全局除主屏倍率。
- **焦点**：独立 `Qt.Tool` 无框置顶，显示前设 [WA_ShowWithoutActivating](https://doc.qt.io/qt-6/qt.html#WidgetAttribute-enum) 和 [WindowDoesNotAcceptFocus](https://doc.qt.io/qt-6/qt.html#WindowType-enum)；按钮要可点击，不设 `WindowTransparentForInput`，不调用[现有主动激活逻辑](../interfaces/window_activation.py#L27-L38)。Qt 6.12 Windows 后端分别设置 [WS_EX_NOACTIVATE](https://github.com/qt/qtbase/blob/6.12/src/plugins/platforms/windows/qwindowswindow.cpp#L814-L815)、[SW_SHOWNOACTIVATE](https://github.com/qt/qtbase/blob/6.12/src/plugins/platforms/windows/qwindowswindow.cpp#L2031-L2039)，并在[鼠标激活时返回 MA_NOACTIVATE](https://github.com/qt/qtbase/blob/6.12/src/plugins/platforms/windows/qwindowscontext.cpp#L1112-L1117)，即[不激活且保留鼠标消息](https://learn.microsoft.com/en-us/windows/win32/inputdev/wm-mouseactivate)。保留独立键盘操作入口。

## 兼容性与验证计划（待测）

| 来源 | 一手证据 | 验证重点 |
|---|---|---|
| 浏览器 | Chromium 的 [GetSelection](https://github.com/chromium/chromium/blob/main/ui/accessibility/platform/ax_platform_node_textprovider_win.cc#L51-L101) 找不到端点可成功但无结果，当前只返回单段；[矩形以物理像素实现](https://github.com/chromium/chromium/blob/main/ui/accessibility/platform/ax_platform_node_textrangeprovider_win.cc#L862-L883)。 | Chrome、Edge、Firefox 分测正文、编辑区、iframe、画布；不从 Chromium 外推。 |
| Office | [Word Selection.Text](https://learn.microsoft.com/en-us/office/vba/api/word.selection.text) 无选区也可能返回后一字符；[Excel Selection](https://learn.microsoft.com/en-us/office/vba/api/excel.application.selection) 可能是单元格区域或图片。这是 Office 对象模型，不是 UIA 保证。 | Word 正文、表格、只读文档；Excel 编辑态与整格分测，不把选对象当选词。 |
| PDF | [Chrome 可对扫描件 OCR](https://support.google.com/chrome/answer/16215622?hl=en)；[Chromium PDF 源码](https://github.com/chromium/chromium/blob/main/pdf/pdf_view_web_plugin.cc#L3477-L3485)在普通复制与辅助复制权限均无时停止发送后续无障碍内容。 | 浏览器及 Acrobat 分测文本层、扫描、受限 PDF；可见或可复制不代表有 UIA 范围，不绕限制。 |
| 终端 | [Microsoft Terminal 项目](https://github.com/microsoft/terminal/blob/main/src/types/ScreenInfoUiaProviderBase.cpp#L198-L238)有选区提供器，未选时返回光标范围。 | 默认排除；隔离环境分测 Terminal、传统控制台、块选、回滚，禁止注入按键。 |

**建议验收**：隔离测试账号只用合成内容，按应用版本分别记录命中、漏报、误弹、耗时和失败原因。覆盖反向拖选、双击、Shift 选区、纯光标、切窗竞态、慢或退出的提供器，以及 100%/150%/200% 混合 DPI、左上副屏与屏边。目标：受支持样例稳定后到显示 P95 ≤ 250 ms；显示及点击均不改前台、原选区或后续输入去向；敏感样例零正文读取、未授权零发送、无隐式剪贴板改动。未通过的组合不启用自动模式。

## 飞书参考：AI 划词工具

用户明确指定飞书为交互参考；截图文字本身不能证明具体实现。飞书帮助中心[《使用 AI 划词工具》](https://www.feishu.cn/hc/zh-CN/articles/998919688730-使用-ai-划词工具)（[英文版](https://www.feishu.cn/hc/en-US/articles/998919688730-use-the-ai-text-selection-toolbar)）标注该功能为桌面端内测（V7.46.6 起）：打开飞书后，在消息、邮件、任务或外部浏览器、备忘录等场景用鼠标划选即可唤起工具栏；不支持消息输入框和飞书云文档。点击「AI 搜索」会携选区跳转知识问答并发起对话；「翻译」「解释」可查看结果后继续提问。RenaClip 可借鉴这种快捷操作与追问分工，以及「在当前应用中禁用」入口。该说明未披露 Windows 取词机制，也未证实第三方可直接接入该工具栏。
