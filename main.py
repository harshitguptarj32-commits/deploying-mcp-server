from fastmcp import FastMCP
import sqlite3, csv, json, calendar, os, io
from zoneinfo import ZoneInfo
from datetime import datetime
from pathlib import Path
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from contextlib import contextmanager

# CLOUD CHANGE: FastMCP Cloud imports this module-level server object.
# Configure private/authenticated access in the hosting platform before use.
mcp = FastMCP('Premium Expense Tracker')

# REMOTE CHANGE 2: Configurable timezone and persistent storage.
TZ = ZoneInfo(os.environ.get('MCP_TIMEZONE', 'Asia/Kolkata'))
def today():
    return datetime.now(TZ).date()
BASE = Path(__file__).resolve().parent
# Use a writable temporary directory on Linux cloud containers.
# Keep the existing project data directory on Windows.
DEFAULT_DATA = BASE / 'data' if os.name == 'nt' else Path('/tmp/expense_tracker')
DATA = Path(os.environ.get('MCP_DATA_DIR', str(DEFAULT_DATA))).resolve()
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / 'expenses.db'
CATEGORIES = {'food': ['zomato','swiggy','restaurant','pizza','groceries'], 'transport':['uber','ola','fuel','petrol','train'], 'shopping':['amazon','flipkart','clothes'], 'education':['course','book','college','udemy'], 'entertainment':['movie','netflix','spotify'], 'health':['medicine','hospital','doctor'], 'housing':['rent','electricity','water'], 'salary':['salary'], 'freelance':['freelance']}

@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    try:
        with con: yield con
    finally: con.close()

with db() as c:
    # REMOTE CHANGE 3: WAL improves concurrent reader/writer access.
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript('''
    CREATE TABLE IF NOT EXISTS transactions(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL CHECK(kind IN ('expense','income')), amount INTEGER NOT NULL CHECK(amount>0), category TEXT NOT NULL, description TEXT NOT NULL, day TEXT NOT NULL, payment TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS tx_day ON transactions(day,kind,category);
    CREATE TABLE IF NOT EXISTS budgets(month TEXT, category TEXT, amount INTEGER CHECK(amount>0), PRIMARY KEY(month,category));
    CREATE TABLE IF NOT EXISTS subscriptions(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, amount INTEGER CHECK(amount>0), renewal TEXT NOT NULL, cycle TEXT CHECK(cycle IN ('monthly','yearly')), active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, target INTEGER CHECK(target>0), saved INTEGER DEFAULT 0 CHECK(saved>=0));
    ''')

def money(x):
    d = Decimal(str(x))
    if not d.is_finite() or d <= 0 or d > Decimal('1000000000'): raise ValueError('Amount must be positive and at most 1 billion INR')
    p = int((d*100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    if p <= 0: raise ValueError('Amount must be at least one paisa')
    return p

def rupees(p): return p/100

def day(s=None): return date.fromisoformat(s).isoformat() if s else today().isoformat()
def month(s=None):
    s = s or today().strftime('%Y-%m')
    if len(s)!=7 or date.fromisoformat(s+'-01').strftime('%Y-%m')!=s: raise ValueError('Use YYYY-MM')
    return s

def category(s):
    s=s.strip().lower()
    if not s: raise ValueError('Category cannot be empty')
    return s

def auto(desc):
    return next((k for k,words in CATEGORIES.items() if any(w in desc.lower() for w in words)), 'other')

def txrow(r):
    d=dict(r); d['amount']=rupees(d['amount']); return d

def add(kind, amount, description, cat, transaction_date, payment):
    cat=category(cat) if cat else auto(description)
    with db() as c:
        cur=c.execute('INSERT INTO transactions(kind,amount,category,description,day,payment) VALUES(?,?,?,?,?,?)',(kind,money(amount),cat,description,day(transaction_date),payment))
        return txrow(c.execute('SELECT * FROM transactions WHERE id=?',(cur.lastrowid,)).fetchone())

@mcp.tool
def add_expense(amount: float, description: str, category: str | None=None, transaction_date: str | None=None, payment: str='UPI') -> dict:
    """Record an expense in INR. Date is YYYY-MM-DD; category is inferred if omitted."""
    return add('expense',amount,description,category,transaction_date,payment)

@mcp.tool
def add_income(amount: float, description: str, category: str | None=None, transaction_date: str | None=None, payment: str='bank') -> dict:
    """Record income in INR."""
    return add('income',amount,description,category,transaction_date,payment)

@mcp.tool
def list_transactions(month_filter: str | None=None, kind: str | None=None, category_filter: str | None=None, search: str | None=None, limit: int=100, offset: int=0) -> list:
    """Filter transactions by month, kind, category or description; supports pagination."""
    clauses=[]; args=[]
    for col,val in [('substr(day,1,7)',month(month_filter) if month_filter else None),('kind',kind),('category',category(category_filter) if category_filter else None)]:
        if val is not None: clauses.append(col+'=?'); args.append(val)
    if search: clauses.append('instr(lower(description),lower(?))>0'); args.append(search)
    if kind not in (None,'expense','income'): raise ValueError('Invalid kind')
    sql='SELECT * FROM transactions'+(' WHERE '+' AND '.join(clauses) if clauses else '')+' ORDER BY day DESC,id DESC LIMIT ? OFFSET ?'
    with db() as c: return [txrow(r) for r in c.execute(sql, args+[max(1,min(limit,1000)),max(0,offset)])]

@mcp.tool
def update_transaction(transaction_id: int, amount: float | None=None, description: str | None=None, new_category: str | None=None, transaction_date: str | None=None, payment: str | None=None) -> dict:
    """Update only supplied fields of an existing transaction."""
    fields={'amount':money(amount) if amount is not None else None,'description':description,'category':category(new_category) if new_category is not None else None,'day':day(transaction_date) if transaction_date is not None else None,'payment':payment}
    fields={k:v for k,v in fields.items() if v is not None}
    with db() as c:
        if fields: c.execute('UPDATE transactions SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',[*fields.values(),transaction_id])
        r=c.execute('SELECT * FROM transactions WHERE id=?',(transaction_id,)).fetchone()
        if not r: raise ValueError('Transaction not found')
        return txrow(r)

@mcp.tool
def delete_transaction(transaction_id: int, confirm: bool=False) -> dict:
    """Permanently delete one transaction. Ask the user for explicit confirmation first."""
    if not confirm: return {'deleted':False,'message':'Explicit confirmation required'}
    with db() as c: return {'deleted':c.execute('DELETE FROM transactions WHERE id=?',(transaction_id,)).rowcount==1}

@mcp.tool
def set_budget(category_name: str, amount: float, target_month: str | None=None) -> dict:
    """Set or replace a monthly category budget in INR."""
    m=month(target_month); cat=category(category_name); p=money(amount)
    with db() as c: c.execute('INSERT INTO budgets VALUES(?,?,?) ON CONFLICT(month,category) DO UPDATE SET amount=excluded.amount',(m,cat,p))
    return {'month':m,'category':cat,'budget':rupees(p)}

def budget_data(m):
    with db() as c:
        rows=c.execute('''SELECT b.category,b.amount,coalesce(sum(t.amount),0) spent FROM budgets b LEFT JOIN transactions t ON t.category=b.category AND t.kind='expense' AND substr(t.day,1,7)=b.month WHERE b.month=? GROUP BY b.category,b.amount''',(m,)).fetchall()
    return [{'category':r['category'],'budget':rupees(r['amount']),'spent':rupees(r['spent']),'remaining':rupees(r['amount']-r['spent']),'status':'over budget' if r['spent']>r['amount'] else 'at risk' if r['spent']>=.8*r['amount'] else 'on track'} for r in rows]

@mcp.tool
def budget_status(target_month: str | None=None) -> list:
    """Check category budgets and flag spending above 80 percent."""
    return budget_data(month(target_month))

def summary(m):
    with db() as c:
        rows=c.execute('SELECT kind,category,sum(amount) total,count(*) n FROM transactions WHERE substr(day,1,7)=? GROUP BY kind,category',(m,)).fetchall()
    inc=sum(r['total'] for r in rows if r['kind']=='income'); exp=sum(r['total'] for r in rows if r['kind']=='expense')
    return {'month':m,'currency':'INR','income':rupees(inc),'expenses':rupees(exp),'net_cash_flow':rupees(inc-exp),'savings_rate_percent':round(100*(inc-exp)/inc,2) if inc else None,'expense_categories':{r['category']:rupees(r['total']) for r in rows if r['kind']=='expense'},'transaction_count':sum(r['n'] for r in rows)}

@mcp.tool
def monthly_summary(target_month: str | None=None) -> dict:
    """Get monthly income, expenses, net cash flow and category distribution."""
    return summary(month(target_month))

@mcp.tool
def spending_trends(months: int=6) -> list:
    """Compare up to 24 calendar months including the current partial month."""
    if not 1<=months<=24: raise ValueError('months must be 1 to 24')
    d=today().replace(day=1); out=[]
    for _ in range(months):
        out.append(summary(d.strftime('%Y-%m'))); d=(d-timedelta(days=1)).replace(day=1)
    out.reverse()
    for i,r in enumerate(out):
        prev=out[i-1]['expenses'] if i else 0
        r['expense_change_percent']=round(100*(r['expenses']-prev)/prev,2) if prev else None
    return out

@mcp.tool
def add_subscription(name: str, amount: float, next_renewal: str, cycle: str='monthly') -> dict:
    """Track a recurring payment without automatically charging or recording it."""
    if cycle not in ('monthly','yearly'): raise ValueError('Invalid cycle')
    with db() as c:
        cur=c.execute('INSERT INTO subscriptions(name,amount,renewal,cycle) VALUES(?,?,?,?)',(name,money(amount),day(next_renewal),cycle))
        return {'id':cur.lastrowid,'name':name}

@mcp.tool
def list_subscriptions(upcoming_days: int | None=None) -> list:
    """List active subscriptions, optionally filtering to upcoming and overdue renewals."""
    with db() as c:
        rows=c.execute('SELECT * FROM subscriptions WHERE active=1 ORDER BY renewal').fetchall()
    cutoff=today()+timedelta(days=max(0,upcoming_days or 0))
    return [txrow(r) for r in rows if upcoming_days is None or date.fromisoformat(r['renewal'])<=cutoff]

@mcp.tool
def advance_subscription(subscription_id: int) -> dict:
    """Advance a renewal by one billing cycle after user confirms payment; does not add an expense."""
    with db() as c:
        r=c.execute('SELECT * FROM subscriptions WHERE id=? AND active=1',(subscription_id,)).fetchone()
        if not r: raise ValueError('Subscription not found')
        d=date.fromisoformat(r['renewal']); n=d.year*12+d.month-1+(1 if r['cycle']=='monthly' else 12); y,m=divmod(n,12); m+=1
        new=date(y,m,min(d.day,calendar.monthrange(y,m)[1])).isoformat()
        c.execute('UPDATE subscriptions SET renewal=? WHERE id=?',(new,subscription_id)); return {'id':subscription_id,'next_renewal':new}

@mcp.tool
def cancel_subscription(subscription_id: int, confirm: bool=False) -> dict:
    """Stop tracking a subscription after explicit user confirmation; does not cancel provider billing."""
    if not confirm: return {'updated':False,'message':'Confirmation required'}
    with db() as c: return {'updated':c.execute('UPDATE subscriptions SET active=0 WHERE id=? AND active=1',(subscription_id,)).rowcount==1}

@mcp.tool
def create_savings_goal(name: str, target_amount: float) -> dict:
    """Create a savings target in INR."""
    with db() as c:
        cur=c.execute('INSERT INTO goals(name,target) VALUES(?,?)',(name,money(target_amount))); return {'id':cur.lastrowid,'name':name,'target':target_amount}

@mcp.tool
def contribute_to_goal(goal_id: int, amount: float) -> dict:
    """Record a contribution to a goal; does not transfer money or create an expense."""
    with db() as c:
        if not c.execute('UPDATE goals SET saved=saved+? WHERE id=?',(money(amount),goal_id)).rowcount: raise ValueError('Goal not found')
        r=c.execute('SELECT * FROM goals WHERE id=?',(goal_id,)).fetchone(); return {'id':goal_id,'saved':rupees(r['saved']),'target':rupees(r['target'])}

@mcp.tool
def savings_goals() -> list:
    """List savings goals and completion percentages."""
    with db() as c: return [{'id':r['id'],'name':r['name'],'target':rupees(r['target']),'saved':rupees(r['saved']),'remaining':rupees(max(0,r['target']-r['saved'])),'progress_percent':round(100*r['saved']/r['target'],2)} for r in c.execute('SELECT * FROM goals')]

@mcp.tool
def financial_insights(target_month: str | None=None) -> dict:
    """Generate rule-based insights, unusual spending flags and a heuristic health score."""
    m=month(target_month); s=summary(m); b=budget_data(m); cats=s['expense_categories']; rate=s['savings_rate_percent']
    with db() as c:
        rows=c.execute("SELECT * FROM transactions WHERE kind='expense' AND substr(day,1,7)=?",(m,)).fetchall()
    amounts=sorted(r['amount'] for r in rows); median=amounts[len(amounts)//2] if amounts else 0
    unusual=[txrow(r) for r in rows if len(rows)>=5 and r['amount']>3*median]
    score=None if rate is None else round(max(0,min(100,50+rate-10*sum(x['status']=='over budget' for x in b))))
    return {'summary':s,'largest_category':max(cats,key=cats.get) if cats else None,'budget_alerts':[x for x in b if x['status']!='on track'],'unusual_expenses':unusual,'health_score':score,'score_note':'Illustrative heuristic only; not a credit score. Unusual means above three times the monthly expense median (at least five expenses).'}

@mcp.tool
def export_monthly_report(target_month: str | None=None) -> dict:
    """Return monthly CSV content to the remote client, not a server-local path."""
    # REMOTE CHANGE 4: Return portable CSV data over MCP.
    m=month(target_month)
    with db() as c: rows=c.execute('SELECT * FROM transactions WHERE substr(day,1,7)=? ORDER BY day,id',(m,)).fetchall()
    def safe(v): return "'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v
    f=io.StringIO(newline='')
    w=csv.DictWriter(f,fieldnames=['id','kind','amount','category','description','day','payment']); w.writeheader()
    for r in rows: w.writerow({k:safe(v) for k,v in txrow(r).items()})
    return {'filename':f'{m}_transactions.csv','csv_content':f.getvalue(),'rows':len(rows),'summary':summary(m)}

@mcp.resource('finance://dashboard')
def dashboard() -> str:
    """Current month financial dashboard."""
    m=month(); return json.dumps({'summary':summary(m),'budgets':budget_data(m)},indent=2)

@mcp.resource('finance://categories')
def categories() -> str:
    """Default automatic categorization rules."""
    return json.dumps(CATEGORIES,indent=2)

@mcp.prompt
def financial_review(target_month: str='') -> str:
    """Template for an evidence-based monthly financial review."""
    return f'Use monthly_summary, budget_status and financial_insights for {month(target_month or None)}. Explain spending, savings, budget risks and practical improvements. Do not invent missing data.'

@mcp.prompt
def budget_planning(target_month: str='') -> str:
    """Template for planning a monthly budget."""
    return f'Use spending_trends and monthly_summary to propose a realistic INR budget for {month(target_month or None)}. Ask about missing income and obligations. Obtain approval before calling set_budget.'

# CLOUD CHANGE: Cloud manages the HTTP listener when importing main:mcp.
# This entry point is only for local HTTP testing.
if __name__ == '__main__':
    mcp.run(transport='http', host='127.0.0.1', port=8000, path='/mcp')
