"""HTML for the deliberately unfriendly 2014-era backoffice.

Old-school on purpose: table layout, cryptic field names (txtExtRef, ddlOrderType),
type codes instead of words, an XHR submit that swallows server errors and spins forever.
"""

from __future__ import annotations

from html import escape
from string import Template
from typing import Optional

from .chaos import PageEffects
from .db import OrderRow

_CSS = """
body{margin:0;background:#d4d0c8;font:12px Tahoma,'PMingLiU','Microsoft JhengHei',sans-serif;color:#000}
.top{background:linear-gradient(#0a246a,#3a6ea5);color:#fff;padding:6px 10px;font-weight:bold}
.top small{font-weight:normal;color:#c8d8f0}
.nav{background:#ece9d8;border-bottom:1px solid #808080;padding:4px 10px}
.nav a{color:#00c;margin-right:14px}
.wrap{padding:10px;max-width:100%;box-sizing:border-box}
.box{background:#fff;border:2px inset #808080;padding:8px;overflow-x:auto}
table.grid{border-collapse:collapse;min-width:640px}
table.grid th{background:#ece9d8;border:1px solid #808080;padding:3px 6px;text-align:left;white-space:nowrap}
table.grid td{border:1px solid #c0c0c0;padding:3px 6px;white-space:nowrap}
table.frm td{padding:4px}
td.lbl{background:#ece9d8;text-align:right;white-space:nowrap}
input[type=text],input[type=password],select{border:2px inset #808080;font:12px Tahoma,sans-serif;padding:2px;max-width:100%}
input[type=button],input[type=submit]{font:12px Tahoma,sans-serif;padding:3px 12px;border:2px outset #fff;background:#d4d0c8}
.msg-ok{color:#060;font-weight:bold;margin:8px 0}
.msg-err{color:#c00;font-weight:bold;margin:8px 0}
.mask{position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:1000}
.notice{position:absolute;left:50%;top:30%;transform:translateX(-50%);width:min(380px,90vw);background:#ffffe1;border:2px solid #000;padding:12px;box-sizing:border-box}
.notice h3{margin:0 0 8px;color:#c00}
#divProcessing .notice{background:#fff;text-align:center}
.foot{color:#555;padding:10px}
label{white-space:nowrap}
"""

_LAYOUT = Template("""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$title - LegacyERP 2014</title><style>$css</style></head>
<body>
<div class="top">LegacyERP 訂單管理系統 <small>v2.3.1 build 20140611 (建議使用 IE8 以上瀏覽器)</small></div>
$nav
<div class="wrap">$body</div>
<div class="foot">Copyright (c) 2014 LegacyERP. 如有問題請洽資訊室分機 2014。</div>
$extra
</body></html>""")

_NAV = """<div class="nav">登入者：$user ｜ <a href="/legacy/orders">訂單查詢</a><a href="/legacy/orders/new">新增訂單</a><a href="/legacy/logout">登出</a></div>"""


# The 2025 UI update: every id the 2014 pages expose is renamed (a human sees the same page and
# can still use it; anything that drives the page by its old ids breaks).
_REVISION_2025 = [
    ('id="gvOrders"', 'id="tblOrderList"'),
    ('id="lblCount"', 'id="spnTotal"'),
    ('id="tdEmpty"', 'id="tdNoData"'),
    ("frmOrder", "orderEntryForm"),  # form id, form name and the submit script all follow
    ('id="btnSubmit"', 'id="btnSaveOrder"'),
    ('value="提交訂單"', 'value="儲存訂單"'),
]


def _revise(page: str, revision: str) -> str:
    if revision == "2014":
        return page
    for old, new in _REVISION_2025:
        page = page.replace(old, new)
    return page


def _page(title: str, body: str, *, user: Optional[str] = None, extra: str = "") -> str:
    nav = Template(_NAV).substitute(user=escape(user)) if user else ""
    return _LAYOUT.substitute(title=escape(title), css=_CSS, nav=nav, body=body, extra=extra)


def login_page(*, error: str = "", next_url: str = "/legacy/orders") -> str:
    err = f'<div class="msg-err" id="lblLoginMsg">{escape(error)}</div>' if error else ""
    body = f"""
<div class="box" style="max-width:360px">
<form method="post" action="/legacy/login" name="frmLogin">
<input type="hidden" name="next" value="{escape(next_url)}">
<table class="frm">
<tr><td class="lbl">使用者代號</td><td><input type="text" name="txtUser" autocomplete="off"></td></tr>
<tr><td class="lbl">密　　碼</td><td><input type="password" name="txtPwd"></td></tr>
<tr><td></td><td><input type="submit" name="btnLogin" value="登　入"></td></tr>
</table>
</form>
{err}
</div>"""
    return _page("系統登入", body)


def orders_page(
    *, user: str, rows: list[OrderRow], total: int, query: str, exact: bool, page: int, page_size: int,
    effects: PageEffects, revision: str = "2014",
) -> str:
    pages = max(1, -(-total // page_size))
    if rows:
        trs = "\n".join(
            f'<tr class="gvRow"><td>{r.erp_order_no}</td><td>{escape(r.external_id)}</td>'
            f"<td>{escape(r.customer_code)}</td><td>{escape(r.sku)}</td><td>{r.quantity}</td>"
            f"<td>{r.unit_price}</td><td>{'W' if r.order_type == 'wholesale' else 'R'}</td>"
            f"<td>{'WEB' if r.created_via == 'web' else 'API'}</td><td>{escape(r.created_at[:19])}</td></tr>"
            for r in rows
        )
    else:
        trs = '<tr><td colspan="9" id="tdEmpty">查無資料</td></tr>'
    body = f"""
<form method="get" action="/legacy/orders" name="frmQuery">
外部單號：<input type="text" name="txtQuery" value="{escape(query)}">
<label><input type="radio" name="rdoMode" value="like" {'' if exact else 'checked'}>部分符合</label>
<label><input type="radio" name="rdoMode" value="exact" {'checked' if exact else ''}>完全符合</label>
<input type="submit" value="查　詢">
</form>
<div class="box" style="margin-top:8px">
<table class="grid" id="gvOrders">
<tr><th>ERP單號</th><th>外部單號</th><th>客戶</th><th>料號</th><th>數量</th><th>單價</th><th>類</th><th>來源</th><th>建立時間(UTC)</th></tr>
{trs}
</table>
</div>
<div id="lblCount">共 {total} 筆，第 {page}/{pages} 頁</div>"""
    return _revise(_page("訂單查詢", body, user=user, extra=_notice_html(effects)), revision)


def new_order_page(*, user: str, effects: PageEffects, revision: str = "2014") -> str:
    body = """
<div class="box" style="max-width:520px">
<form id="frmOrder" name="frmOrder" onsubmit="return false;">
<table class="frm">
<tr><td class="lbl">外部單號 *</td><td><input type="text" name="txtExtRef" maxlength="64"></td></tr>
<tr><td class="lbl">客戶代碼 *</td><td><input type="text" name="txtCustCode" maxlength="5"></td></tr>
<tr><td class="lbl">料　　號 *</td><td><input type="text" name="txtSku" maxlength="8"></td></tr>
<tr><td class="lbl">數　　量 *</td><td><input type="text" name="txtQty" maxlength="4"></td></tr>
<tr><td class="lbl">單　　價 *</td><td><input type="text" name="txtPrice" maxlength="10"></td></tr>
<tr><td class="lbl">訂單類型 *</td><td><select name="ddlOrderType">
  <option value="">--請選擇--</option><option value="R">R-零售</option><option value="W">W-批發</option>
</select></td></tr>
</table>
<input type="button" id="btnSubmit" value="提交訂單" onclick="submitOrder()">
<input type="button" value="清　除" onclick="document.getElementById('frmOrder').reset()">
</form>
<div id="lblMsg"></div>
</div>
<div id="divProcessing" class="mask" style="display:none"><div class="notice">處理中，請勿關閉視窗或重複提交…</div></div>"""
    script = """
<script>
function submitOrder(){
  var f=document.getElementById('frmOrder'), msg=document.getElementById('lblMsg');
  msg.className=''; msg.textContent='';
  document.getElementById('divProcessing').style.display='block';
  var xhr=new XMLHttpRequest();
  xhr.open('POST','/legacy/orders/submit',true);
  xhr.setRequestHeader('Content-Type','application/x-www-form-urlencoded');
  xhr.onreadystatechange=function(){
    if(xhr.readyState!==4){return;}
    if(xhr.status===401){location.href='/legacy/login?next=/legacy/orders/new';return;}
    if(xhr.status!==200){return;} /* 2014 年的 bug：錯誤被吞掉，轉圈圈永遠不會停 */
    var r=JSON.parse(xhr.responseText);
    document.getElementById('divProcessing').style.display='none';
    if(r.ok){msg.className='msg-ok';msg.textContent='訂單建立成功！ERP 單號：'+r.erp_order_no;}
    else{msg.className='msg-err';msg.textContent='錯誤：'+r.msg;}
  };
  xhr.send(new URLSearchParams(new FormData(f)).toString());
}
</script>"""
    return _revise(_page("新增訂單", body, user=user, extra=script + _notice_html(effects)), revision)


def _notice_html(effects: PageEffects) -> str:
    if not effects.modal:
        return ""
    return f"""
<div id="divNotice" class="mask" style="display:none"><div class="notice">
<h3>【系統公告】</h3>
<p>本系統將於本週六 02:00~06:00 進行例行維護，屆時暫停服務。請各單位提早完成作業。</p>
<p>※ 請勿使用上一頁功能，以免資料重複。</p>
<input type="button" id="btnNoticeOk" value="我知道了" onclick="document.getElementById('divNotice').style.display='none'">
</div></div>
<script>setTimeout(function(){{document.getElementById('divNotice').style.display='block';}}, {int(effects.modal_after_ms)});</script>"""
