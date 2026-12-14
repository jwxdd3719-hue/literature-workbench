"""Conservative local accounting. No implicit prices, no release on ambiguous delivery."""
import datetime
import hashlib
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from .db import fetch_one, scalar, fetch_dicts
from .research import require


@dataclass(frozen=True)
class Rate:
    revision: str
    currency: str
    maximum: int
    monthly: int
    requests: int
    valid_until: int
    output_tokens: int
    request_cap: int

    def check(self):
        import time
        require(self.valid_until>time.time() and self.currency and self.revision and
                all(type(v) is int and v>0 for v in (self.maximum,self.monthly,self.requests,self.output_tokens,self.request_cap))
                and self.maximum<=self.request_cap,"无可靠价格或请求上界，已暂停。")


class Ledger:
    def __init__(self,path):
        self.path=path.resolve()
        self.identity=None

    def provision(self):
        with self.path.open("xb"):
            pass
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""CREATE TABLE identity(id TEXT PRIMARY KEY);
            INSERT INTO identity VALUES(lower(hex(randomblob(16))));
            CREATE TABLE holds(id TEXT PRIMARY KEY, account TEXT, currency TEXT, month TEXT,
              amount INTEGER, state TEXT, fingerprint TEXT UNIQUE, library TEXT NOT NULL,
              reserved INTEGER NOT NULL, receipt TEXT, reconciled TEXT, instance TEXT NOT NULL);
            CREATE INDEX ledger_account_month ON holds(account,currency,month);
            CREATE INDEX ledger_library_month ON holds(library,currency,month);""")
            self.identity=scalar(db, "SELECT id FROM identity")
        return self.identity

    def open(self):
        require(self.identity and self.path.is_file(),"共享账本不可用，已暂停。")
        return sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True)

    def verify(self,db):
        row=fetch_one(db, "SELECT id FROM identity")
        require(row and row[0]==self.identity,"账本实例不符。")
        require({"library","reserved","receipt","reconciled","instance"}<={row[1] for row in db.execute("PRAGMA table_info(holds)")},
                "共享账本版本不支持分库额度。")

    def assert_ready(self):
        with closing(self.open()) as db:
            self.verify(db)

    @staticmethod
    def usage(db, currency, month, scope, value):
        column = {"account": "account", "library": "library"}[scope]
        return fetch_one(db, f"""SELECT coalesce(sum(amount),0),count(*) FROM holds
            WHERE {column}=? AND currency=? AND (month=? OR state IN ('held','unknown'))""", (value, currency, month))

    def available(self, account, rate, library, budget):
        month = datetime.date.today().strftime("%Y-%m")
        with closing(self.open()) as db:
            self.verify(db)
            shared, shared_count = self.usage(db, rate.currency, month, "account", account)
            own, own_count = self.usage(db, rate.currency, month, "library", library)
            actual = scalar(db, """SELECT coalesce(sum(amount),0) FROM holds WHERE library=? AND currency=?
                                   AND month=? AND state='charged'""", (library,rate.currency,month))
        return dict(actual=actual, occupied=own, remaining=max(0,min(rate.monthly-shared,budget["monthly"]-own)),
                    requests=max(0,min(rate.requests-shared_count,budget["requests"]-own_count)), month=month)

    def reserve(self,account,rate,key,*,library="",budget=None,instance=""):
        rate.check()
        month=datetime.date.today().strftime("%Y-%m")
        with closing(self.open()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            self.verify(db)
            prior=fetch_one(db, "SELECT state FROM holds WHERE fingerprint=?",(key,))
            require(not prior,"已预留或结果未知，禁止重发。")
            limits = [("account", account, rate.monthly, rate.requests, "共享额度不足。")]
            if budget:
                limits.append(("library", library, budget["monthly"], budget["requests"], "当前文献库额度不足。"))
            for scope, value, monthly, requests, message in limits:
                total, count = self.usage(db, rate.currency, month, scope, value)
                require(total + rate.maximum <= monthly and count < requests, message)
            ident=uuid.uuid4().hex
            db.execute("""INSERT INTO holds(id,account,currency,month,amount,state,fingerprint,library,reserved,instance)
                VALUES(?,?,?,?,?,'held',?,?,?,?)""",(ident,account,rate.currency,month,rate.maximum,key,library,rate.maximum,instance))
            return ident

    def settle(self,ident,status):
        with closing(self.open()) as db,db:
            require(status in ("unknown","charged","bounded"))
            self.verify(db)
            db.execute("UPDATE holds SET state=? WHERE id=? AND state='held'",(status,ident))

    def snapshot(self,library,instance=""):
        with closing(self.open()) as db:
            db.row_factory=sqlite3.Row
            self.verify(db)
            month=datetime.date.today().strftime("%Y-%m")
            totals=fetch_dicts(db, """SELECT currency,state,count(*) AS requests,sum(amount) AS amount
                FROM holds WHERE library=? AND (month=? OR state IN ('held','unknown'))
                GROUP BY currency,state ORDER BY currency,state""",(library,month))
            calls=fetch_dicts(db, """SELECT id,currency,month,amount,state,reserved,reconciled,
                instance=? AS local_instance FROM holds WHERE library=? ORDER BY rowid DESC LIMIT 100""",(instance,library))
            return {"month":month,"totals":totals,"calls":calls}

    def reconcile(self,library,ident,amount,proof,*,instance=""):
        require(type(amount) is int and amount>=0 and isinstance(proof,str) and 1<=len(proof.strip())<=120
                and proof.isprintable(),"请核对实际金额及账单凭证编号。")
        reference=hashlib.sha256(proof.strip().encode()).hexdigest()
        with closing(self.open()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            self.verify(db)
            row=fetch_one(db, "SELECT state,reserved,amount,receipt FROM holds WHERE library=? AND id=? AND instance=?",
                           (library,ident,instance))
            require(row and amount<=row[1],"账单金额超出原预留，或调用不属于当前文献库。")
            if row[0]=="charged":
                require(row[2]==amount and row[3]==reference,"本条账单已核对。")
                return True
            require(row[0] in ("held","unknown","bounded"),"调用状态不可核对。")
            db.execute("""UPDATE holds SET state='charged',amount=?,receipt=?,reconciled=CURRENT_TIMESTAMP
                          WHERE library=? AND id=?""",(amount,reference,library,ident))
            return True
