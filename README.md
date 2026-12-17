# iqing2epub

将 iqing（轻文文库）App 的离线缓存导出为 EPUB 3。

## 为什么

iqing 已停服，下载过的小说只剩设备上的缓存：正文是逐章的 `content.json`，书名、作者、简介、章节顺序在 App 私有目录的 SQLite 库里。本工具把它们合成标准 EPUB，脱离 App 长期保存。

## 要求

- Python ≥ 3.14（用标准库 `compression.zstd` 解开 App 数据备份），无第三方依赖。
- 每台设备的 `sdcard` 目录 dump，需包含：
  - `iQing/data/book/book{id}/volume{id}/chapter{id}/content.json`，插图与 `content.json` 同目录，封面在书根目录；
  - `DataBackup/apps/in.iqing.app/user_0/user.tar.zst`，内含 `in.iqing.app/databases/iqing`（SQLite）。

## 用法

```
python iqing2epub.py --dump data/iQing-手机最终版 --dump data/iQing-模拟器最终版 --out output
```

- `--dump` 可重复，传 `sdcard` 本身或其父目录都行；多台设备的书目与章节取并集。
- `--only <bookId>` 只导出指定书。
- 输出：每本一个 `书名 - 作者.epub`，外加 `report.md`。

## EPUB 结构

- EPUB 3，附 NCX 兼容旧阅读器；元数据含 `dc:title` / `dc:creator` / `dc:description`（简介）/ `dc:publisher`（文库）/ `dc:source`（原始 URL）/ `dc:date`。
- 封面页、简介页（作者、文库、连载状态、字数、创建与更新日期、来源、简介）。
- 目录分卷 → 章节两级，只有一卷的书扁平化。
- 章内插图内嵌；图片按文件头识别真实格式，App 把 WebP 存成了 `.jpg` / `.png`。

## 合并规则

- 书目按 `book{id}` 去重，章节按 `chapter{id}` 去重；同一章多台设备都有时取文件数与总字节数更多的一份。
- 元数据库按表主键合并，先出现的 dump 优先，空字段由后出现的补齐。
- 卷序、章序取自数据库 `volume_order` / `chapter_order`，数据库里没有的按 id 排在最后。

## 报告

`report.md` 列出：

- 缺章：数据库有章节记录、但任何设备上都没下载到正文的章节；
- 其他问题：正文引用但设备上不存在的插图、无法识别的图片格式、空章节、写入失败。

## 已知限制

- 纯离线，不联网补封面、补缺章。
- 不迁移阅读进度与书签。
- 插图保持 WebP 原样；KOReader、Calibre、阅读/legado 均可显示，个别老阅读器会显示占位符。
- 正文原样保留，包括作者留言与「【图侵删】」之类标注。

## 数据

`data/` 与 `output/` 已 gitignore。