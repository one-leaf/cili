# 引用样式速查

本文件是写作速查，不是标准原文；学校/期刊模板优先。引用核查只确认条目是否存在、元数据是否匹配，格式由作者按目标样式处理。

## 先选样式

| 场景 | 常用样式 |
|---|---|
| 中文期刊/学位论文 | GB/T 7714-2015（顺序编码制） |
| 心理学、教育学、社会科学 | APA 7 |
| 工程、计算机、IEEE 会议/期刊 | IEEE |
| 人文、历史、部分社会科学 | Chicago（Notes-Bibliography 或 Author-Date） |
| 医学、生命科学 | Vancouver |

不确定时看三处：学校模板、目标期刊 Author Guidelines、同刊近期论文。

## 通用规则

- 正文引用与文末条目必须一一对应；没有正文引用的条目不列，正文引用必须有条目。
- 作者名、年份、标题、期刊/出版社、卷期、页码、DOI 按样式顺序排列。
- DOI 优先用 `https://doi.org/...` 形式；没有 DOI 时按样式决定是否给 URL。
- 标题大小写按样式：APA 句子式，Chicago/IEEE 标题式，GB/T 7714 一般保留原题。
- 中文文献：作者、题名、文献类型标识（如 `[J]`、`[M]`、`[D]`）、出版地、出版社、年份、页码。
- 英文文献中的中国作者姓名按原刊写法，不擅自改写。
- 预印本、数据集、软件、网页都要标类型与访问日期（按样式要求）。

## APA 7（作者-年份）

正文：

- 单作者：`(Wang, 2023)` 或 `Wang (2023)`；
- 两作者：`(Wang & Li, 2023)`；
- 三作者及以上：`(Wang et al., 2023)`；
- 直接引用加页码：`(Wang, 2023, p. 45)`。

文末：

- 期刊：`Author, A. A., & Author, B. B. (Year). Title of article. Journal Name, volume(issue), pages. https://doi.org/xxx`
- 图书：`Author, A. A. (Year). Title of book (2nd ed.). Publisher.`
- 网页：`Author or Organization. (Year, Month Day). Title. Site Name. URL`

要点：作者姓在前、名缩写；年份在括号内；期刊名与卷号斜体；标题句子式大写。

## GB/T 7714-2015（顺序编码制）

正文：`[1]`、`[2-4]`，按出现顺序编号；同一处多篇用 `[1,3,5]`。

文末：

- 期刊：`[1] 作者. 题名[J]. 刊名, 年, 卷(期): 起止页码.`
- 图书：`[2] 作者. 书名[M]. 版次. 出版地: 出版社, 年: 页码.`
- 学位论文：`[3] 作者. 题名[D]. 保存地: 保存单位, 年.`
- 电子资源：`[4] 作者. 题名[EB/OL]. (发布日期)[引用日期]. URL.`

要点：作者超过 3 人时按学校要求处理（常见为列前 3 人加“等”）；文献类型标识不能漏；中文标点按标准。

## IEEE（顺序编码）

正文：`[1]`，按出现顺序编号；作者名作句子成分时写 `Smith [1]`。

文末：

- 期刊：`[1] A. B. Author, "Title of paper," Journal Name, vol. 12, no. 3, pp. 45–67, 2023, doi: 10.xxxx/xxxxx.`
- 会议：`[2] A. B. Author, "Title," in Proc. Conf. Name, City, Country, 2023, pp. 1–8.`
- 图书：`[3] A. B. Author, Title of Book, 2nd ed. City, Country: Publisher, 2023.`

要点：作者名首字母在前；文章标题用引号；期刊/会议名斜体；页码用 `pp.`。

## Chicago（两种常用变体）

- Notes-Bibliography：人文常用，脚注/尾注 + 文末 Bibliography。
- Author-Date：社会科学常用，正文 `(Author 2023, 45)` + 文末 References。

要点：脚注首次给完整信息，后续可简写；Bibliography 按作者姓氏字母排序；标题大小写按 Chicago 规则。

## Vancouver（顺序编码）

正文：`[1]` 或上标数字，按出现顺序编号。

文末：

- 期刊：`1. Author AB, Author CD. Title of article. Journal Name. Year;volume(issue):pages.`
- 图书：`2. Author AB. Title of book. Edition. Place: Publisher; Year.`

要点：作者姓在前、名缩写不加点；期刊名按 NLM 缩写；页码不缩写。

## 常见错误

- 正文引用与文末条目数量不一致。
- 同一文献在不同位置格式不统一。
- 把 DOI 写成 `doi:10.xxxx` 而目标样式要求完整 URL（或反之）。
- 中文文献缺文献类型标识，英文文献作者姓名顺序颠倒。
- 网页缺访问日期，预印本当成正式发表。
- 直接引用没有页码，转述却加了引号。

## 与引用核查的分工

- 本技能：按样式写对格式、检查正文与条目对应。
- `citation-check`：核对条目是否真实存在、DOI/标题/作者/年份是否匹配。
- 格式对但条目假 → 引用核查负责；条目真但格式错 → 本技能负责。