# latexmk 配置：中间文件放 build/latex/，最终 PDF 放 output/pdf/
# 在仓库根目录运行：
#   latexmk -xelatex main_zh.tex   # 中文版
#   latexmk -pdf     main.tex      # 英文原版
# 或直接 make pdf-zh / make pdf-en
$aux_dir = 'build/latex';
$out_dir = 'output/pdf';
$bibtex_use = 2;
$pdflatex = 'pdflatex -interaction=nonstopmode -synctex=1 %O %S';
$xelatex  = 'xelatex -interaction=nonstopmode -synctex=1 %O %S';
