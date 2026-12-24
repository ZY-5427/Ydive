"""General-purpose Office COM automation fast lane (PowerPoint / Word / Excel).

Why this exists: Office tasks like "insert a 2cm x 2cm square", "insert a 3x4 table",
"type =SUM(A1:A5) into B6 and format column width" are 100x more reliable via native
Office COM than pixel-clicking tiny ribbon boxes.

IRON SAFETY RULES:
- NEVER calls `.Quit()` on Office applications; NEVER closes user documents/presentations/workbooks.
- Prefers `Marshal.GetActiveObject` to attach to the ALREADY-OPEN application instance.
- Runs PowerShell with `-STA -NoProfile -WindowStyle Hidden` and `CREATE_NO_WINDOW` so no console
  steals foreground from the user's Office window.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

SHAPES = {
    "矩形": 1, "长方形": 1, "正方形": 1, "rectangle": 1, "square": 1,
    "圆角矩形": 5, "rounded": 5, "roundedrectangle": 5,
    "圆": 9, "圆形": 9, "椭圆": 9, "椭圆形": 9, "circle": 9, "oval": 9,
    "三角形": 7, "等腰三角形": 7, "triangle": 7,
    "直角三角形": 8,
    "菱形": 4, "钻石": 4, "diamond": 4,
    "五边形": 56, "正五边形": 56,
    "六边形": 10,
    "平行四边形": 2,
    "梯形": 3,
    "右箭头": 33, "箭头": 33, "arrow": 33,
    "左箭头": 34,
    "五角星": 92, "星形": 92, "星星": 92, "star": 92,
    "心形": 21, "爱心": 21, "heart": 21,
    "月亮": 24,
    "圆柱": 22, "圆柱体": 22,
    "立方体": 14, "正方体": 14,
}



COLOR_RGB = {
    "红": (255, 0, 0), "红色": (255, 0, 0), "标准红": (255, 0, 0), "正红": (255, 0, 0), "大红": (255, 0, 0), "red": (255, 0, 0),
    "蓝": (0, 112, 192), "蓝色": (0, 112, 192), "标准蓝": (0, 112, 192), "深蓝": (31, 78, 120), "浅蓝": (91, 155, 213), "blue": (0, 112, 192),
    "绿": (0, 176, 80), "绿色": (0, 176, 80), "标准绿": (0, 176, 80), "浅绿": (169, 208, 142), "green": (0, 176, 80),
    "黄": (255, 192, 0), "黄色": (255, 192, 0), "标准黄": (255, 192, 0), "yellow": (255, 192, 0),
    "橙": (237, 125, 49), "橙色": (237, 125, 49), "orange": (237, 125, 49),
    "紫": (112, 48, 160), "紫色": (112, 48, 160), "purple": (112, 48, 160),
    "粉": (255, 0, 255), "粉色": (255, 192, 203), "pink": (255, 192, 203),
    "黑": (0, 0, 0), "黑色": (0, 0, 0), "black": (0, 0, 0),
    "白": (255, 255, 255), "白色": (255, 255, 255), "white": (255, 255, 255),
    "灰": (128, 128, 128), "灰色": (165, 165, 165), "gray": (128, 128, 128), "grey": (128, 128, 128),
}


def resolve_color_int(text: str) -> int:
    import re as _re
    raw = (text or "").strip()
    t = raw.lower().lstrip("#")
    if _re.fullmatch(r"[0-9a-f]{6}", t):
        r = int(t[0:2], 16); g = int(t[2:4], 16); b = int(t[4:6], 16)
        return r + g * 256 + b * 65536
    for k, (r, g, b) in COLOR_RGB.items():
        if k in raw or k in t:
            return r + g * 256 + b * 65536
    raise ValueError(f"不支持的颜色名称 {text!r}；可用：红/蓝/绿/黄/橙/紫/粉/黑/白/灰（或标准色/深蓝/浅蓝），或十六进制如 FF0000")



def resolve_shape(name: str) -> int:
    s = (name or "").strip().lower()
    for k, v in SHAPES.items():
        if k.lower() in s:
            return v
    return 1


# Unified PowerShell script driven by JSON env var `OFFICE_OP_JSON`.
# No user input interpolated directly into PS code -> safe against quoting bugs.
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$cfg = ConvertFrom-Json $env:OFFICE_OP_JSON
$op = [string]$cfg.op
$CM_TO_PT = 28.3464567

function Get-App([string]$progId, [string]$appName) {
    try {
        $a = [Runtime.InteropServices.Marshal]::GetActiveObject($progId)
        if ($null -ne $a) { return $a }
    } catch {}
    try {
        $a = New-Object -ComObject $progId
        $a.Visible = $true
        return $a
    } catch {
        throw "$appName 未能启动或未安装 Office"
    }
}

function Select-TargetShape($app, $pres, [string]$targetDesc = '') {
    $win = $app.ActiveWindow
    $sel = $win.Selection
    # If a specific target description is given, select THAT shape by position/id (NO double click, NO text edit!)
    if ($targetDesc -and $targetDesc -notin @('选中', '当前', '已选', 'selected', 'current')) {
        $slide = $win.View.Slide
        $cnt = $slide.Shapes.Count
        if ($cnt -lt 1) { throw '当前幻灯片上没有任何形状' }
        $cands = New-Object System.Collections.ArrayList
        for ($i = 1; $i -le $cnt; $i++) {
            $sh = $slide.Shapes.Item($i)
            $isPh = $false
            try { if ($sh.Type -eq 14) { $isPh = $true } } catch {}
            if (-not $isPh) {
                [void]$cands.Add(@{ id = [int]$sh.Id; cx = [double]$sh.Left + [double]$sh.Width/2; cy = [double]$sh.Top + [double]$sh.Height/2 })
            }
        }
        if ($cands.Count -eq 0) { throw '幻灯片上没有自选图形（只有占位符）' }
        $chosen = $null
        if ($targetDesc -match '第(\d+)') {
            $idx = [int]$Matches[1]
            if ($idx -lt 1 -or $idx -gt $cnt) { throw "第 $idx 个形状不存在（共 $cnt 个）" }
            $shP = $slide.Shapes.Item($idx)
            $rngP = $slide.Shapes.Range([int[]]@($shP.Id))
            $rngP.Select()
            return $rngP
        }
        elseif ($targetDesc -match '最后|最新|刚插') { $chosen = $cands[-1] }
        elseif ($targetDesc -match '右上') { $chosen = $cands | Sort-Object { $_.cx - $_.cy } -Descending | Select-Object -First 1 }
        elseif ($targetDesc -match '右下') { $chosen = $cands | Sort-Object { $_.cx + $_.cy } -Descending | Select-Object -First 1 }
        elseif ($targetDesc -match '左上') { $chosen = $cands | Sort-Object { -$_.cx + $_.cy } -Descending | Select-Object -First 1 }
        elseif ($targetDesc -match '左下') { $chosen = $cands | Sort-Object { -$_.cx - $_.cy } -Descending | Select-Object -First 1 }
        elseif ($targetDesc -match '最右') { $chosen = $cands | Sort-Object { $_.cx } -Descending | Select-Object -First 1 }
        elseif ($targetDesc -match '最左') { $chosen = $cands | Sort-Object { $_.cx } | Select-Object -First 1 }
        elseif ($targetDesc -match '最上') { $chosen = $cands | Sort-Object { $_.cy } | Select-Object -First 1 }
        elseif ($targetDesc -match '最下') { $chosen = $cands | Sort-Object { $_.cy } -Descending | Select-Object -First 1 }
        else { $chosen = $cands[-1] }
        $rngC = $slide.Shapes.Range([int[]]@([int]$chosen.id))
        $rngC.Select()
        return $rngC
    }
    if ($null -eq $sel -or $sel.ShapeRange.Count -eq 0) {
        $slide2 = $win.View.Slide
        $c2 = $slide2.Shapes.Count
        if ($c2 -lt 1) { throw '当前幻灯片没有任何形状可调整' }
        $lastSh = $slide2.Shapes.Item($c2)
        $lastSh.Select()
        $sel = $win.Selection
    }
    return $sel.ShapeRange
}

function Out-Json($obj) {
    $obj | ConvertTo-Json -Compress -Depth 4
}

if ($op -eq 'insert_shape') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    if ($null -eq $pres) { $pres = $app.Presentations.Add($true) }
    $idx = $app.ActiveWindow.View.Slide.SlideIndex
    $slide = $pres.Slides.Item($idx)
    $wPt = [double]$cfg.w * $CM_TO_PT
    $hPt = [double]$cfg.h * $CM_TO_PT
    $left = ([double]$pres.PageSetup.SlideWidth - $wPt) / 2.0
    $top = 90.0
    $shp = $slide.Shapes.AddShape([int]$cfg.shape_id, [single]$left, [single]$top, [single]$wPt, [single]$hPt)
    $shp.LockAspectRatio = 0
    $shp.Width = [single]$wPt
    $shp.Height = [single]$hPt
    if ($cfg.text) { $shp.TextFrame.TextRange.Text = [string]$cfg.text }
    $shp.Select()
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已在第 $idx 页插入形状，实测宽度 $([math]::Round($shp.Width/$CM_TO_PT,2)) cm、高度 $([math]::Round($shp.Height/$CM_TO_PT,2)) cm" }
}
elseif ($op -eq 'resize_shape') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $sel = $app.ActiveWindow.Selection
    if ($null -eq $sel -or $sel.ShapeRange.Count -eq 0) { throw '当前没有选中任何形状，请先点击选中目标形状' }
    $sr = Select-TargetShape $app $pres
    $sr.LockAspectRatio = 0
    $sr.Width = [single]([double]$cfg.w * $CM_TO_PT)
    $sr.Height = [single]([double]$cfg.h * $CM_TO_PT)
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已将选中形状调整为宽 $([math]::Round($sr.Width/$CM_TO_PT,2)) cm、高 $([math]::Round($sr.Height/$CM_TO_PT,2)) cm" }
}
elseif ($op -eq 'add_text') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    if ($null -eq $pres) { $pres = $app.Presentations.Add($true) }
    $idx = $app.ActiveWindow.View.Slide.SlideIndex
    $slide = $pres.Slides.Item($idx)
    $wm = 14.0
    $hm = 2.5
    if ($cfg.w) { $wm = [double]$cfg.w }
    if ($cfg.h) { $hm = [double]$cfg.h }
    $wPt = $wm * $CM_TO_PT
    $hPt = $hm * $CM_TO_PT
    $left = ([double]$pres.PageSetup.SlideWidth - $wPt) / 2.0
    $top = 120.0
    $tb = $slide.Shapes.AddTextbox(1, [single]$left, [single]$top, [single]$wPt, [single]$hPt)  # msoTextOrientationHorizontal=1
    $tb.TextFrame.TextRange.Text = [string]$cfg.text
    if ($cfg.font_size) { $tb.TextFrame.TextRange.Font.Size = [single]$cfg.font_size }
    $tb.Select()
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已在第 $idx 页插入文本框：「$($cfg.text)」" }
}
elseif ($op -eq 'add_slide') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    if ($null -eq $pres) { $pres = $app.Presentations.Add($true) }
    $idx = $app.ActiveWindow.View.Slide.SlideIndex
    $newSlide = $pres.Slides.Add($idx + 1, 2)  # ppLayoutText = 2
    $app.ActiveWindow.View.GotoSlide($newSlide.SlideIndex)
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已新建第 $($newSlide.SlideIndex) 页幻灯片并切到该页" }
}
elseif ($op -eq 'ppt_select') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    $target = [string]$cfg.target
    $rngSel = Select-TargetShape $app $pres $target
    $nSel = $rngSel.Count
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已用对象模型精确选中 $nSel 个形状（没有触发文字输入框），后续可直接 place_ppt / align_objects 操作" }
}
elseif ($op -eq 'ppt_place') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    $slideW = [double]$pres.PageSetup.SlideWidth
    $slideH = [double]$pres.PageSetup.SlideHeight
    $sr = Select-TargetShape $app $pres ([string]$cfg.from_target)
    $m = [double]$cfg.margin * $CM_TO_PT
    $pos = [string]$cfg.position

    # Compute target Left / Top for first shape so that the requested edge aligns with slide edge
    $w0 = [double]$sr.Width
    $h0 = [double]$sr.Height
    if ($pos -match '左|left') { $newLeft = $m } elseif ($pos -match '右|right') { $newLeft = $slideW - $w0 - $m } else { $newLeft = ($slideW - $w0) / 2.0 }
    if ($pos -match '上|顶|top') { $newTop = $m } elseif ($pos -match '下|底|bottom') { $newTop = $slideH - $h0 - $m } else { $newTop = ($slideH - $h0) / 2.0 }

    if ($cfg.do_copy) {
        $copied = $sr.Copy()
        $app.ActiveWindow.Paste() | Out-Null
        $sr = $app.ActiveWindow.Selection.ShapeRange
    }
    # Apply relative offset preserving relative geometry for multi-selection
    $dx = $newLeft - [double]$sr.Left
    $dy = $newTop - [double]$sr.Top
    for ($i = 1; $i -le $sr.Count; $i++) {
        $sh = $sr.Item($i)
        $sh.Left = [single]([double]$sh.Left + $dx)
        $sh.Top = [single]([double]$sh.Top + $dy)
    }
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已将$(if ($cfg.do_copy) { '复制的' } else { '选中的' })形状精确移动到画板位置 [$pos]（左边距 $([math]::Round($sh.Left/$CM_TO_PT,2))cm，上边距 $([math]::Round($sh.Top/$CM_TO_PT,2))cm，距右边缘 $([math]::Round(($slideW - ($sh.Left + $sh.Width))/$CM_TO_PT,2))cm，距下边缘 $([math]::Round(($slideH - ($sh.Top + $sh.Height))/$CM_TO_PT,2))cm）" }
}
elseif ($op -eq 'ppt_align') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    $slideW = [double]$pres.PageSetup.SlideWidth
    $slideH = [double]$pres.PageSetup.SlideHeight
    $sr = Select-TargetShape $app $pres
    $mode = [string]$cfg.align_mode
    $m = [double]$cfg.margin * $CM_TO_PT
    for ($i = 1; $i -le $sr.Count; $i++) {
        $sh = $sr.Item($i)
        if ($mode -match '左') { $sh.Left = [single]$m }
        elseif ($mode -match '右') { $sh.Left = [single]($slideW - [double]$sh.Width - $m) }
        elseif ($mode -match '水平居中') { $sh.Left = [single](($slideW - [double]$sh.Width) / 2.0) }
        elseif ($mode -match '顶|上') { $sh.Top = [single]$m }
        elseif ($mode -match '底|下') { $sh.Top = [single]($slideH - [double]$sh.Height - $m) }
        elseif ($mode -match '垂直居中') { $sh.Top = [single](($slideH - [double]$sh.Height) / 2.0) }
        else { throw "未知对齐方式: $mode" }
    }
    $sh0 = $sr.Item(1)
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已完成画布[$mode]对齐：左 $([math]::Round($sh0.Left/$CM_TO_PT,2))cm、上 $([math]::Round($sh0.Top/$CM_TO_PT,2))cm，右缘距画布右缘 $([math]::Round(($slideW-$sh0.Left-$sh0.Width)/$CM_TO_PT,2))cm" }
}
elseif ($op -eq 'ppt_offset') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $sr = Select-TargetShape $app $pres
    $dx = [double]$cfg.dx * $CM_TO_PT
    $dy = [double]$cfg.dy * $CM_TO_PT
    for ($i = 1; $i -le $sr.Count; $i++) {
        $sh = $sr.Item($i)
        $sh.Left = [single]([double]$sh.Left + $dx)
        $sh.Top = [single]([double]$sh.Top + $dy)
    }
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已将选中形状精确平移：水平 $dx cm（$($cfg.dx) cm）、垂直 $dy cm（$($cfg.dy) cm）" }
}
elseif ($op -eq 'ppt_align_objects') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    if ($null -eq $pres) { throw '当前没有打开的 PPT 演示文稿' }
    $slideW = [double]$pres.PageSetup.SlideWidth
    $slideH = [double]$pres.PageSetup.SlideHeight
    $win = $app.ActiveWindow
    $sel = $win.Selection
    # 1. Check what is CURRENTLY selected BEFORE touching anything
    $selectedIds = @()
    $selType = 0
    if ($null -ne $sel) {
        try { $selType = [int]$sel.Type } catch {}
        if ($selType -eq 7 -or $selType -eq 2 -or $selType -eq 3) {  # msoSelectionShapes=7 (7 covers shape ranges; check Count safely)
            try {
                $cnt0 = $sel.ShapeRange.Count
                if ($cnt0 -gt 0) { for ($k = 1; $k -le $cnt0; $k++) { $selectedIds += [int]$sel.ShapeRange.Item($k).Id } }
            } catch {}
        }
    }
    $relCanvas = [bool]$cfg.relative_to_canvas
    $m = [double]$cfg.margin * $CM_TO_PT
    $mode = [string]$cfg.align_mode

    # If user gave specific shape names or only 1 selected and asked relative alignment:
    if (-not $relCanvas -and $selectedIds.Count -lt 2) {
        throw "当前只选中了 $($selectedIds.Count) 个形状：对象之间的互相[顶/左/居中]对齐需要同时选中至少 2 个形状。请先用 Ctrl 键点选两个形状，或直接告诉我「对齐到画布边缘」。"
    }

    if ($relCanvas) {
        # Align selected shapes to slide canvas edges (keep multi-selection!)
        $minL = 1e9; $minT = 1e9; $maxR = -1e9; $maxB = -1e9
        $shs = @()
        foreach ($id in $selectedIds) { $shs += $win.Presentation.Slides.Item($win.View.Slide.SlideIndex).Shapes.Range(@($id)) }
        # simpler direct loop via selection.ShapeRange item by Id search on slide:
        $slide = $win.View.Slide
        $objs = New-Object System.Collections.ArrayList
        foreach ($id in $selectedIds) { [void]$objs.Add($slide.Shapes.Range(@($id))) }
        if ($mode -match '左') { foreach ($o in $objs) { $o.Left = [single]$m } }
        elseif ($mode -match '右') { foreach ($o in $objs) { $o.Left = [single]($slideW - [double]$o.Width - $m) } }
        elseif ($mode -match '顶|上') { foreach ($o in $objs) { $o.Top = [single]$m } }
        elseif ($mode -match '底|下') { foreach ($o in $objs) { $o.Top = [single]($slideH - [double]$o.Height - $m) } }
        elseif ($mode -match '水平居中') { foreach ($o in $objs) { $o.Left = [single](($slideW - [double]$o.Width) / 2.0) } }
        elseif ($mode -match '垂直居中') { foreach ($o in $objs) { $o.Top = [single](($slideH - [double]$o.Height) / 2.0) } }
        else { throw "未知对齐方式: $mode" }
    } else {
        # RELATIVE alignment among selected shapes (equivalent to 形状格式 -> 排列 -> 对齐):
        # Use native ShapeRange.Align! msoAlignLefts=1, msoAlignCenters=2, msoAlignRights=3, msoAlignTops=4, msoAlignMiddles=5, msoAlignBottoms=6
        $slide = $win.View.Slide
        $rng = $slide.Shapes.Range([int[]]$selectedIds)
        $alCode = 0
        if ($mode -match '左') { $alCode = 1 }           # msoAlignLefts
        elseif ($mode -match '水平居中') { $alCode = 2 } # msoAlignCenters (horizontal centers)
        elseif ($mode -match '右') { $alCode = 3 }       # msoAlignRights
        elseif ($mode -match '顶|上') { $alCode = 4 }    # msoAlignTops
        elseif ($mode -match '垂直居中|中') { $alCode = 5 } # msoAlignMiddles (vertical middle)
        elseif ($mode -match '底|下') { $alCode = 6 }    # msoAlignBottoms
        else { throw "未知对象对齐方式: $mode" }
        # Native ShapeRange.Align(Align, RelativeTo) — RelativeTo=0 (msoFalse -> align relative to each other!)
        $rng.Align($alCode, 0)
    }

    # 2. RESTORE exact multi-selection so shapes stay selected afterwards!
    try {
        $rngFinal = $win.View.Slide.Shapes.Range([int[]]$selectedIds)
        $rngFinal.Select()
    } catch {}
    $lastO = $win.View.Slide.Shapes.Range([int[]]$selectedIds).Item(1)
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已对选中的 $($selectedIds.Count) 个对象完成「$(if ($relCanvas) { '相对画板边缘' } else { '形状之间互相' })$(if ($relCanvas) { $mode } else { '排列-' + $mode })」对齐（不是文本对齐！）。当前仍保持选中这 $($selectedIds.Count) 个对象，位置坐标：左 $([math]::Round($lastO.Left/$CM_TO_PT,2))cm、顶 $([math]::Round($lastO.Top/$CM_TO_PT,2))cm。" }
}
elseif ($op -eq 'ppt_fill_color' -or $op -eq 'ppt_line_color') {
    $app = Get-App 'PowerPoint.Application' 'PowerPoint'
    $pres = $app.ActivePresentation
    $sr = Select-TargetShape $app $pres ''
    $oleCol = [int64]$cfg.ole_color
    if ($oleCol -gt 2147483647) { $oleCol = $oleCol - 4294967296 }
    $oleColInt = [int]$oleCol
    if ($op -eq 'ppt_fill_color') {
        for ($i = 1; $i -le $sr.Count; $i++) {
            $sh = $sr.Item($i)
            $sh.Fill.Visible = -1
            $sh.Fill.Solid()
            $sh.Fill.ForeColor.RGB = $oleColInt
        }
        $kind_cn = "形状填充颜色"
    } else {
        for ($i = 1; $i -le $sr.Count; $i++) {
            $sh = $sr.Item($i)
            $sh.Line.Visible = -1
            $sh.Line.ForeColor.RGB = $oleColInt
        }
        $kind_cn = "形状轮廓颜色"
    }
    try { $sr.Select() } catch {}
    Out-Json @{ ok = $true; app = 'PowerPoint'; result = "已将 $($sr.Count) 个选中形状的$kind_cn设为 $($cfg.color_name)（原生精确设置，未改变选中状态）" }
}
elseif ($op -eq 'word_text') {
    $app = Get-App 'Word.Application' 'Word'
    $doc = $app.ActiveDocument
    if ($null -eq $doc) { $doc = $app.Documents.Add() }
    $sel = $app.Selection
    $sel.TypeText([string]$cfg.text)
    Out-Json @{ ok = $true; app = 'Word'; result = "已在光标处插入文字：「$($cfg.text)」" }
}
elseif ($op -eq 'word_table') {
    $app = Get-App 'Word.Application' 'Word'
    $doc = $app.ActiveDocument
    if ($null -eq $doc) { $doc = $app.Documents.Add() }
    $r = [int]$cfg.rows; $c = [int]$cfg.cols
    if ($r -lt 1 -or $c -lt 1 -or $r -gt 100 -or $c -gt 50) { throw '表格行列数超出合理范围 (1-100 行, 1-50 列)' }
    $rng = $app.Selection.Range
    $tbl = $doc.Tables.Add($rng, $r, $c)
    $tbl.Borders.Enable = 1
    $app.Selection.EndKey(6) | Out-Null  # wdStory=6 move cursor below table
    Out-Json @{ ok = $true; app = 'Word'; result = "已插入 $r 行 × $c 列的表格（带边框）" }
}
elseif ($op -eq 'word_align') {
    $app = Get-App 'Word.Application' 'Word'
    $doc = $app.ActiveDocument
    if ($null -eq $doc) { throw '当前没有打开的 Word 文档' }
    $sel = $app.Selection
    $scope = [string]$cfg.scope
    $mode = [string]$cfg.align_mode
    # wdAlignParagraphLeft=0, Center=1, Right=2, Justify=3 (两端对齐), Distribute=4 (分散对齐)
    $alCode = 3
    if ($mode -match '左') { $alCode = 0 }
    elseif ($mode -match '居中|中心') { $alCode = 1 }
    elseif ($mode -match '右') { $alCode = 2 }
    elseif ($mode -match '分散') { $alCode = 4 }
    elseif ($mode -match '两端|两端对齐|justify') { $alCode = 3 }

    # Target paragraphs: 'all' => whole doc; else if user selected text -> selected paragraphs; else current cursor paragraph
    if ($scope -eq 'all') {
        $doc.Content.ParagraphFormat.Alignment = $alCode
        $cntP = $doc.Paragraphs.Count
    } else {
        if ($sel.Range.Text.Length -gt 1 -or $sel.Paragraphs.Count -gt 1) {
            $sel.ParagraphFormat.Alignment = $alCode
            $cntP = $sel.Paragraphs.Count
        } else {
            $sel.Paragraphs.Item(1).Alignment = $alCode
            $cntP = 1
        }
        # Keep user's selection intact (re-select same range so highlight isn't lost)
        try { $sel.Range.Select() } catch {}
    }
    $modeName = if ($alCode -eq 0) { '左对齐' } elseif ($alCode -eq 1) { '居中对齐' } elseif ($alCode -eq 2) { '右对齐' } elseif ($alCode -eq 4) { '分散对齐' } else { '两端对齐' }
    Out-Json @{ ok = $true; app = 'Word'; result = "已完成 Word 段落[$modeName]（作用于 $cntP 个段落），选区保持不变" }
}
elseif ($op -eq 'word_font') {
    $app = Get-App 'Word.Application' 'Word'
    if ($null -eq $app.ActiveDocument) { throw '当前没有打开的 Word 文档' }
    $sel = $app.Selection
    $rng = if ($cfg.scope -eq 'all') { $app.ActiveDocument.Content } else { $sel.Range }
    $oldSelText = $sel.Range.Text
    if ($cfg.font_name) { $rng.Font.NameFarEast = [string]$cfg.font_name; $rng.Font.Name = [string]$cfg.font_name }
    if ($cfg.font_size_pt) { $rng.Font.Size = [single]$cfg.font_size_pt }
    try { if ($cfg.scope -ne 'all') { $rng.Select() } } catch {}
    Out-Json @{ ok = $true; app = 'Word'; result = "已设置文字格式（字体: $($cfg.font_name)，字号: $($cfg.font_size_pt) 磅），选区保持不变" }
}
elseif ($op -eq 'word_paragraph') {
    $app = Get-App 'Word.Application' 'Word'
    if ($null -eq $app.ActiveDocument) { throw '当前没有打开的 Word 文档' }
    $sel = $app.Selection
    $pf = if ($cfg.scope -eq 'all') { $app.ActiveDocument.Content.ParagraphFormat } else { $sel.ParagraphFormat }
    if ($cfg.first_indent_chars) {
        # CharacterUnitFirstLineIndent sets indent in character units (2 = 首行缩进2字符)
        try { $pf.CharacterUnitFirstLineIndent = [single]$cfg.first_indent_chars } catch { $pf.FirstLineIndent = [single]$cfg.first_indent_chars * 12.0 }
    }
    if ($cfg.line_spacing_mult) {
        $mult = [double]$cfg.line_spacing_mult
        # wdLineSpaceMultiple = 5; LineSpacing in points = mult * 12
        $pf.LineSpacingRule = 5
        $pf.LineSpacing = [single]($mult * 12.0)
    }
    try { if ($cfg.scope -ne 'all') { $sel.Range.Select() } } catch {}
    Out-Json @{ ok = $true; app = 'Word'; result = "已完成段落格式设置（首行缩进: $($cfg.first_indent_chars) 字符，行距倍数: $($cfg.line_spacing_mult)）" }
}
elseif ($op -eq 'excel_cell') {
    $app = Get-App 'Excel.Application' 'Excel'
    $wb = $app.ActiveWorkbook
    if ($null -eq $wb) { $wb = $app.Workbooks.Add() }
    $ws = $app.ActiveSheet
    $cell = [string]$cfg.cell
    $val = [string]$cfg.text
    # Numeric strings should be written as numbers, formulas start with '='
    if ($val.StartsWith('=')) {
        $ws.Range($cell).Formula = $val
    } else {
        $num = 0.0
        if ([double]::TryParse($val, [ref]$num)) { $ws.Range($cell).Value2 = $num } else { $ws.Range($cell).Value2 = $val }
    }
    Out-Json @{ ok = $true; app = 'Excel'; result = "已将工作表 [$($ws.Name)] 单元格 $cell 设为 $val" }
}
elseif ($op -eq 'excel_read') {
    $app = Get-App 'Excel.Application' 'Excel'
    $ws = $app.ActiveSheet
    $cell = [string]$cfg.cell
    $v = $ws.Range($cell).Value2
    Out-Json @{ ok = $true; app = 'Excel'; result = "单元格 $cell 的当前值 = $v" }
}
elseif ($op -eq 'office_save') {
    $app = $null
    foreach ($prog in @('PowerPoint.Application', 'Word.Application', 'Excel.Application')) {
        try { $app = [Runtime.InteropServices.Marshal]::GetActiveObject($prog); break } catch {}
    }
    if ($null -eq $app) { throw '当前没有正在运行的 Office 应用' }
    if ($null -ne $app.ActivePresentation) { $app.ActivePresentation.Save(); Out-Json @{ ok = $true; result = '已保存当前 PPT 演示文稿' } }
    elseif ($null -ne $app.ActiveDocument) { $app.ActiveDocument.Save(); Out-Json @{ ok = $true; result = '已保存当前 Word 文档' } }
    elseif ($null -ne $app.ActiveWorkbook) { $app.ActiveWorkbook.Save(); Out-Json @{ ok = $true; result = '已保存当前 Excel 工作簿' } }
}
else {
    throw "Unknown office op: $op"
}
"""


def run_office_op(cfg: dict, timeout: float = 25.0) -> str:
    if sys.platform != "win32":
        raise RuntimeError("office 自动化仅支持 Windows")
    env = os.environ.copy()
    env["OFFICE_OP_JSON"] = json.dumps(cfg, ensure_ascii=False)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    p = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command", _PS_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=flags,
    )
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    json_lines = [ln for ln in out.splitlines() if ln.strip().startswith("{")]
    if p.returncode != 0 or not json_lines:
        raise RuntimeError(f"Office 自动化未执行成功（未关闭任何窗口）：{(err or out or '无输出')[:240]}")
    d = json.loads(json_lines[-1])
    return d.get("result") + "。请直接写 done 向用户汇报完成，不要再去点击尺寸框或重复插入。"


def parse_office_args(text: str) -> dict:
    """Parse `office <subcommand> ...` payload into cfg dict."""
    import shlex
    t = (text or "").strip()
    parts = t.split(None, 1)
    if not parts:
        raise ValueError("office 需要子命令，如 office insert_shape 矩形 2 2")
    sub = parts[0].strip().lower()
    rest = parts[1] if len(parts) > 1 else ""

    def parse_cm_pair(s: str) -> tuple[float, float]:
        toks = s.replace("，", " ").replace("×", " ").replace("*", " ").split()
        # Extract trailing two numbers
        nums = []
        for tok in reversed(toks):
            tok_c = tok.rstrip("厘米cm").strip('"').strip("'")
            try:
                nums.insert(0, float(tok_c))
                if len(nums) == 2:
                    break
            except ValueError:
                break
        if len(nums) != 2:
            raise ValueError(f"需要宽和高两个厘米数值（如 2 2），收到：{s[:60]}")
        w, h = nums
        if not (0.1 <= w <= 100 and 0.1 <= h <= 100):
            raise ValueError(f"尺寸超出 0.1–100 cm 合理范围：{w} x {h}")
        return w, h

    if sub in ("insert_shape", "shape", "插入形状", "插入正方形", "插入矩形"):
        toks = rest.split()
        # First token is shape name (may be quoted), remaining are dimensions
        sname = "矩形"
        dim_s = rest
        if rest.startswith('"') and '"' in rest[1:]:
            q2 = rest.index('"', 1)
            sname = rest[1:q2]
            dim_s = rest[q2 + 1:]
        else:
            tlist = rest.split()
            if tlist and not tlist[0][0].isdigit():
                sname = tlist[0]
                dim_s = " ".join(tlist[1:])
        w, h = parse_cm_pair(dim_s)
        return {"op": "insert_shape", "shape_id": resolve_shape(sname), "shape_name": sname, "w": w, "h": h}

    if sub in ("resize_shape", "resize", "改大小"):
        w, h = parse_cm_pair(rest)
        return {"op": "resize_shape", "w": w, "h": h}

    if sub in ("add_text", "text", "加文本"):
        toks = rest.split()
        txt = ""
        extra = ""
        if rest.startswith('"') and '"' in rest[1:]:
            q2 = rest.index('"', 1)
            txt = rest[1:q2]
            extra = rest[q2 + 1:].strip()
        else:
            txt = rest.strip()
        cfg: dict = {"op": "add_text", "text": txt}
        if extra:
            nums = extra.split()
            try:
                cfg["font_size"] = float(nums[0])
                if len(nums) >= 3:
                    cfg["w"], cfg["h"] = float(nums[1]), float(nums[2])
            except Exception:
                pass
        return cfg

    if sub in ("align_objects", "align_multi", "对象对齐", "多选对齐"):
        # `office align_objects 顶对齐 [相对画布|相对彼此]`
        # NOTE: default is RELATIVE TO EACH OTHER (排列 -> 对齐), NEVER text alignment!
        raw_s = rest.replace('"', '').strip()
        rel_canvas = False
        if "相对画布" in raw_s or "画板" in raw_s or "幻灯片" in raw_s or "画布" in raw_s:
            rel_canvas = True
            raw_s = raw_s.replace("相对画布", "").replace("对齐到画板", "").replace("画板", "").replace("画布", "").replace("幻灯片", "").strip()
        toks_a = raw_s.split()
        mode = toks_a[0] if toks_a else ""
        # Accept `office align_objects 右对齐 0` optional margin for canvas mode
        margin = 0.0
        for tok in toks_a[1:]:
            try:
                margin = float(tok)
            except ValueError:
                if "画布" in tok or "画板" in tok:
                    rel_canvas = True
        mode_clean = mode.replace("边缘对齐", "").replace("边对齐", "").replace("对齐", "")
        syn = {
            "顶端": "顶", "顶部": "顶", "上": "顶",
            "底端": "底", "底部": "底", "下": "底",
            "左端": "左", "左侧": "左",
            "右端": "右", "右侧": "右",
            "水平居中": "水平居中", "横向居中": "水平居中", "左右居中": "水平居中",
            "垂直居中": "垂直居中", "纵向居中": "垂直居中", "上下居中": "垂直居中", "中部": "垂直居中",
        }
        mode_final = syn.get(mode_clean, mode_clean)
        return {"op": "ppt_align_objects", "align_mode": mode_final, "relative_to_canvas": rel_canvas, "margin": margin}

    if sub in ("select_ppt", "ppt_select", "select_shape"):
        tgt = rest.replace('"', '').strip() or "最后"
        return {"op": "ppt_select", "target": tgt}

    if sub in ("place_ppt", "ppt_place", "move_to", "放到", "移动到"):
        # Usage:
        #   office place_ppt 右下 [边距cm]            (move currently selected shape)
        #   office place_ppt 右上 右下 [边距cm]       (find shape at 右上 and move it to 右下 — no mouse selection/double-click!)
        pos_map = {
            "右下方": "右下", "右下角": "右下", "右下": "右下", "右下侧": "右下",
            "右上方": "右上", "右上角": "右上", "右上": "右上",
            "左下方": "左下", "左下角": "左下", "左下": "左下",
            "左上方": "左上", "左上角": "左上", "左上": "左上",
            "居中": "居中", "中心": "居中", "中间": "居中",
            "底部居中": "下中", "底中": "下中", "下方居中": "下中",
            "顶部居中": "上中", "顶中": "上中", "上方居中": "上中",
            "右边缘": "右中", "右侧居中": "右中", "右中": "右中",
            "左边缘": "左中", "左侧居中": "左中", "左中": "左中",
        }
        tlist = rest.replace('"', '').split()
        if not tlist:
            raise ValueError("place_ppt 需要位置，如 office place_ppt 右下 0.5 或 office place_ppt 右上 右下 1")
        pos_norm = pos_map.get(tlist[0], tlist[0])
        from_target = ""
        margin = 1.5
        if len(tlist) >= 2:
            t2 = tlist[1]
            if t2 in pos_map or t2.startswith("第") or t2 in ("最后", "最右", "最左", "最上", "最下"):
                from_target = tlist[0]
                pos_norm = pos_map.get(t2, t2)
                if len(tlist) >= 3:
                    try:
                        margin = float(tlist[2])
                    except ValueError:
                        pass
            else:
                try:
                    margin = float(t2)
                except ValueError:
                    pass
        return {"op": "ppt_place", "position": pos_norm, "margin": margin, "do_copy": False, "from_target": from_target}

    if sub in ("copy_to_ppt", "ppt_copy_to", "copy_to"):
        # Copy currently selected shape and place copy at target position on slide
        toks = rest.replace('"', '').split()
        pos = toks[0] if toks else "右下"
        pos_map = {
            "右下方": "右下", "右下角": "右下", "右上": "右上", "右上角": "右上",
            "左下": "左下", "左下方": "左下", "左上": "左上", "左上角": "左上",
            "居中": "居中", "底部居中": "下中", "顶部居中": "上中",
        }
        pos_norm = pos_map.get(pos, pos)
        margin = 1.5
        if len(toks) >= 2:
            try:
                margin = float(toks[1])
            except ValueError:
                pass
        return {"op": "ppt_place", "position": pos_norm, "margin": margin, "do_copy": True}

    if sub in ("align_ppt", "ppt_align", "align"):
        al = rest.replace('"', '').strip()
        margin = 1.5
        parts_a = al.split()
        if parts_a:
            mode = parts_a[0]
            if len(parts_a) > 1:
                try:
                    margin = float(parts_a[1])
                except ValueError:
                    pass
            # synonyms: 右对齐 -> 右; 左对齐 -> 左; 下对齐 -> 底; 底边对齐 -> 底
            mode = mode.replace("边缘对齐", "").replace("边对齐", "").replace("对齐", "")
        else:
            raise ValueError("align_ppt 需要对齐方式（左/右/顶/底/水平居中/垂直居中）")
        return {"op": "ppt_align", "align_mode": mode, "margin": margin}

    if sub in ("offset_ppt", "ppt_offset", "nudge_cm"):
        nums_o = rest.replace('"', '').split()
        if len(nums_o) < 2:
            raise ValueError("offset_ppt 需要 dx dy（厘米，右/下为正，左/上为负），如 office offset_ppt 1 -0.5")
        return {"op": "ppt_offset", "dx": float(nums_o[0]), "dy": float(nums_o[1])}

    if sub in ("add_slide", "新幻灯片"):
        return {"op": "add_slide"}

    if sub in ("word_text", "word", "word_insert"):
        txt = rest.strip().strip('"')
        if not txt:
            raise ValueError("word_text 需要要输入的文字内容")
        return {"op": "word_text", "text": txt}

    if sub in ("word_table", "table", "插表格"):
        toks = rest.replace("×", " ").replace("x", " ").split()
        nums = []
        for tok in toks:
            tok2 = tok.rstrip("行列").strip()
            if tok2.isdigit():
                nums.append(int(tok2))
        if len(nums) < 2:
            raise ValueError("word_table 需要行数和列数（如 office word_table 3 4）")
        return {"op": "word_table", "rows": nums[0], "cols": nums[1]}

    if sub in ("word_align", "word_justify", "段落对齐", "对齐段落"):
        raw_a = rest.replace('"', '').strip()
        scope = "selection"
        if "全文" in raw_a or "整篇" in raw_a or "所有" in raw_a:
            scope = "all"
            for w_del in ("全文", "整篇", "所有段落", "所有"):
                raw_a = raw_a.replace(w_del, "")
        tok0 = raw_a.strip().split()[0] if raw_a.strip() else "两端对齐"
        m_map = {"左": "左对齐", "右": "右对齐", "中": "居中", "中间": "居中", "两端": "两端对齐", "分散": "分散对齐",
                 "left": "左对齐", "right": "右对齐", "center": "居中", "justify": "两端对齐"}
        mode = m_map.get(tok0, tok0)
        return {"op": "word_align", "align_mode": mode, "scope": scope}

    if sub in ("word_font", "字体", "字号"):
        raw_f = rest.replace('"', '').strip()
        scope = "all" if any(w in raw_f for w in ("全文", "整篇")) else "selection"
        raw_f = raw_f.replace("全文", "").replace("整篇", "").strip()
        tokens_f = raw_f.split()
        font_name = ""
        size_pt = 0.0
        CN_SIZES = {
            "初号": 42, "小初": 36, "一号": 26, "小一": 24, "二号": 22, "小二": 18,
            "三号": 16, "小三": 15, "四号": 14, "小四": 12, "五号": 10.5, "小五": 9,
            "六号": 7.5, "小六": 6.5, "七号": 5.5, "八号": 5,
        }
        for tok in tokens_f:
            t_clean = tok.rstrip("磅号ptPT").strip() if tok.endswith(("磅", "pt", "PT")) else tok
            if tok in CN_SIZES:
                size_pt = CN_SIZES[tok]
            else:
                try:
                    size_pt = float(tok_c2 := tok.rstrip("磅").rstrip("pt").rstrip("PT"))
                except ValueError:
                    font_name = font_name or tok
        return {"op": "word_font", "font_name": font_name, "font_size_pt": size_pt, "scope": scope}

    if sub in ("word_indent", "word_spacing", "缩进", "行距"):
        # Accept office word_indent 2  OR office word_spacing 1.5
        toks_s = rest.replace('"', '').split()
        first_ind = 0.0
        ls_mult = 0.0
        for tok in toks_s:
            tl = tok.lower()
            if "缩进" in tok or sub in ("word_indent", "缩进"):
                num_t = tok.replace("首行缩进", "").replace("缩进", "").replace("字符", "").strip()
                try:
                    first_ind = float(num_t)
                except ValueError:
                    pass
            elif "行距" in tok or sub in ("word_spacing", "行距"):
                num_t = tok.replace("倍行距", "").replace("倍", "").replace("行距", "").strip()
                try:
                    ls_mult = float(num_t)
                except ValueError:
                    pass
        scope = "all" if "全文" in rest or "整篇" in rest else "selection"
        return {"op": "word_paragraph", "first_indent_chars": first_ind, "line_spacing_mult": ls_mult, "scope": scope}

    if sub in ("fill_color", "fill", "填充颜色", "改填充", "颜色填充"):
        cname = rest.replace('"', '').strip()
        if not cname:
            raise ValueError("fill_color 需要颜色名，如 office fill_color 红色")
        return {"op": "ppt_fill_color", "color_name": cname, "ole_color": resolve_color_int(cname)}

    if sub in ("line_color", "outline_color", "轮廓颜色", "边框颜色"):
        cname = rest.replace('"', '').strip()
        if not cname:
            raise ValueError("line_color 需要颜色名")
        return {"op": "ppt_line_color", "color_name": cname, "ole_color": resolve_color_int(cname)}

    if sub in ("excel_cell", "cell", "excel_write"):
        # Expect: "A1" "value"
        if rest.startswith('"'):
            q2 = rest.index('"', 1)
            cell = rest[1:q2].strip().upper()
            val = rest[q2 + 1:].strip().strip('"')
        else:
            toks = rest.split(None, 1)
            if len(toks) < 2:
                raise ValueError('excel_cell 格式：office excel_cell "A1" "100"')
            cell, val = toks[0].strip('"').upper(), toks[1].strip().strip('"')
        return {"op": "excel_cell", "cell": cell, "text": val}

    if sub in ("excel_read", "read_cell"):
        cell = rest.strip().strip('"').upper()
        if not cell:
            raise ValueError("excel_read 需要单元格地址，如 office excel_read A1")
        return {"op": "excel_read", "cell": cell}

    if sub in ("save", "保存"):
        return {"op": "office_save"}

    raise ValueError(f"未知 office 子命令 {sub!r}；可用：insert_shape / resize_shape / add_text / add_slide / word_text / word_table / excel_cell / excel_read / save")
