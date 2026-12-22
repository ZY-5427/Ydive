from enum import IntFlag

import comtypes.gen._00020430_0000_0000_C000_000000000046_0_2_0 as __wrapper_module__
from comtypes.gen._00020430_0000_0000_C000_000000000046_0_2_0 import (
    Font, OLE_YSIZE_HIMETRIC, FONTUNDERSCORE, IPicture, FONTSIZE,
    Checked, typelib_path, IFontEventsDisp, Default, FontEvents,
    FONTNAME, Picture, OLE_YPOS_PIXELS, FONTITALIC, IEnumVARIANT,
    EXCEPINFO, DISPPARAMS, IUnknown, OLE_XSIZE_HIMETRIC, Color,
    OLE_ENABLEDEFAULTBOOL, Gray, GUID, HRESULT, FONTSTRIKETHROUGH,
    IDispatch, VgaColor, DISPMETHOD, OLE_CANCELBOOL,
    OLE_XSIZE_CONTAINER, Library, BSTR, StdFont, OLE_COLOR, IFont,
    _check_version, OLE_XPOS_HIMETRIC, OLE_XPOS_PIXELS, COMMETHOD,
    _lcid, VARIANT_BOOL, OLE_YPOS_HIMETRIC, OLE_XPOS_CONTAINER,
    OLE_YSIZE_CONTAINER, OLE_HANDLE, IFontDisp, OLE_YSIZE_PIXELS,
    StdPicture, DISPPROPERTY, IPictureDisp, OLE_YPOS_CONTAINER,
    Unchecked, FONTBOLD, OLE_OPTEXCLUSIVE, Monochrome, dispid,
    OLE_XSIZE_PIXELS, CoClass
)


class OLE_TRISTATE(IntFlag):
    Unchecked = 0
    Checked = 1
    Gray = 2


class LoadPictureConstants(IntFlag):
    Default = 0
    Monochrome = 1
    VgaColor = 2
    Color = 4


__all__ = [
    'VgaColor', 'Font', 'OLE_CANCELBOOL', 'OLE_XSIZE_CONTAINER',
    'Library', 'OLE_YSIZE_HIMETRIC', 'FONTUNDERSCORE', 'IPicture',
    'StdFont', 'FONTSIZE', 'OLE_COLOR', 'IFont', 'OLE_TRISTATE',
    'Checked', 'typelib_path', 'OLE_XPOS_HIMETRIC', 'IFontEventsDisp',
    'OLE_XPOS_PIXELS', 'Default', 'FontEvents', 'FONTNAME', 'Picture',
    'OLE_YPOS_PIXELS', 'FONTITALIC', 'OLE_YPOS_HIMETRIC',
    'OLE_XPOS_CONTAINER', 'OLE_YSIZE_CONTAINER', 'OLE_XSIZE_HIMETRIC',
    'Color', 'OLE_ENABLEDEFAULTBOOL', 'OLE_HANDLE', 'IFontDisp',
    'OLE_YSIZE_PIXELS', 'LoadPictureConstants', 'StdPicture', 'Gray',
    'IPictureDisp', 'OLE_YPOS_CONTAINER', 'Unchecked', 'FONTBOLD',
    'OLE_OPTEXCLUSIVE', 'Monochrome', 'OLE_XSIZE_PIXELS',
    'FONTSTRIKETHROUGH'
]

