# 构建入口（参考 The Principles of Diffusion Models 布局约定）：
#   build/latex/    LaTeX 中间文件（aux/bbl/log/toc/...）
#   build/html/     HTML 构建缓存（SVG 缓存、KaTeX 工具、staging、审计报告）
#   build/preview/  PDF 抽样渲染页面 PNG（用于视觉质检）
#   output/pdf/     最终 PDF（main_zh.pdf / main.pdf）
#   output/html/    最终中文 HTML 静态站点（纳入 git 跟踪，clean 不删除）

.PHONY: all pdf-zh pdf-en html validate-html check status preview clean

all: pdf-zh html
## 中文版 PDF：xelatex + bibtex 由 latexmk 自动完成
pdf-zh:
	@mkdir -p build/latex output/pdf
	latexmk -xelatex -interaction=nonstopmode main_zh.tex

## 英文原版 PDF：pdflatex（main.tex，不修改原文件）
pdf-en:
	@mkdir -p build/latex output/pdf
	latexmk -pdf -interaction=nonstopmode main.tex

## 翻译质量自动检查（结构/宏/引用/数值/语法/术语/编译日志）
check:
	python3 scripts/qa_check.py --all --log build/latex/main_zh.log


## 中文版 HTML 站点：需先完成 make pdf-zh 生成 build/latex/main_zh.{aux,bbl}
html:
	@test -f build/latex/main_zh.aux -a -f build/latex/main_zh.bbl || { echo "缺少 main_zh.aux/bbl：请先运行 make pdf-zh"; exit 1; }
	python3 html-tools/build_site.py

## 单独验证已发布的 HTML 站点
validate-html:
	python3 html-tools/validate.py output/html
## 查看各文件翻译与质检进度
status:
	python3 scripts/scaffold.py status

## 将中文 PDF 渲染为 PNG 便于视觉验收
preview:
	@test -f output/pdf/main_zh.pdf || { echo "缺少 output/pdf/main_zh.pdf：请先运行 make pdf-zh"; exit 1; }
	@mkdir -p build/preview
	rm -f build/preview/page-*.png
	pdftoppm -png -r 150 output/pdf/main_zh.pdf build/preview/page
	@echo "已生成 $$(ls build/preview/page-*.png | wc -l | tr -d ' ') 页预览图至 build/preview/"

## 清理中间产物与 PDF 输出
clean:
	rm -rf build output/pdf
	rm -f ./*.aux ./*.log ./*.out ./*.toc ./*.blg ./*.fls ./*.fdb_latexmk ./*.synctex.gz ./*.xdv ./*.dvi ./main_zh.bbl ./*.pdf
