#!/usr/bin/env python3
"""Pembangkit test plan JMeter SIAKAD (tim C).

Menulis file .jmx ke ../jmeter/. Jalankan ulang setelah mengubah skrip ini:

    python tools/gen_jmx.py

Semua parameter yang bisa diubah saat run dibaca lewat __P() sehingga cukup
memberi -JNAMA=nilai di command line (atau lewat run.py).
"""
import pathlib
import xml.etree.ElementTree as ET
import zlib

OUT = pathlib.Path(__file__).resolve().parent.parent / "jmeter"
JMETER_VERSION = "5.6.3"

# --------------------------------------------------------------------------
# Kondisi If Controller (dievaluasi sebagai variable expression -> "true"/"false")
# --------------------------------------------------------------------------
MODE_ON = '${__jexl3("${MODE}" != "off")}'
MODE_AFTER = '${__jexl3("${MODE}" == "after")}'
MODE_TEARDOWN = '${__jexl3("${MODE}" != "off" && "${KEEP}" != "true")}'
TOKEN_OK = '${__jexl3("${TOKEN}" != "NO_TOKEN")}'
KRS_201 = '${__jexl3("${KRS_CODE}" == "201")}'


# --------------------------------------------------------------------------
# Pembangun XML
# --------------------------------------------------------------------------
def _prop(kind, name, value):
    e = ET.Element(kind, name=name)
    if isinstance(value, bool):
        value = "true" if value else "false"
    e.text = str(value)
    return e


def S(name, value):
    return _prop("stringProp", name, value)


def B(name, value):
    return _prop("boolProp", name, value)


def I(name, value):
    return _prop("intProp", name, value)


class T:
    """Satu elemen JMeter beserta anak-anaknya (pasangan elemen + hashTree)."""

    def __init__(self, elem, *kids):
        self.elem = elem
        self.kids = []
        self.add(*kids)

    def add(self, *kids):
        for k in kids:
            if k is None:
                continue
            if isinstance(k, (list, tuple)):
                self.add(*k)
            else:
                self.kids.append(k)
        return self

    def render_into(self, parent_hash):
        parent_hash.append(self.elem)
        h = ET.SubElement(parent_hash, "hashTree")
        for k in self.kids:
            k.render_into(h)


def el(tag, gui, testclass, name, *props):
    e = ET.Element(tag, guiclass=gui, testclass=testclass, testname=name, enabled="true")
    e.extend(props)
    return e


def _empty_args():
    ep = ET.Element(
        "elementProp",
        name="HTTPsampler.Arguments",
        elementType="Arguments",
        guiclass="HTTPArgumentsPanel",
        testclass="Arguments",
        testname="User Defined Variables",
        enabled="true",
    )
    ET.SubElement(ep, "collectionProp", name="Arguments.arguments")
    return ep


def _raw_body(text):
    ep = ET.Element("elementProp", name="HTTPsampler.Arguments", elementType="Arguments")
    cp = ET.SubElement(ep, "collectionProp", name="Arguments.arguments")
    a = ET.SubElement(cp, "elementProp", name="", elementType="HTTPArgument")
    a.extend([B("HTTPArgument.always_encode", False), S("Argument.value", text), S("Argument.metadata", "=")])
    return ep


# --------------------------------------------------------------------------
# Komponen
# --------------------------------------------------------------------------
def http_defaults():
    return T(
        el(
            "ConfigTestElement", "HttpDefaultsGui", "ConfigTestElement", "HTTP Request Defaults",
            _empty_args(),
            S("HTTPSampler.domain", "${HOST}"),
            S("HTTPSampler.port", "${PORT}"),
            S("HTTPSampler.protocol", "http"),
            S("HTTPSampler.contentEncoding", ""),
            S("HTTPSampler.path", ""),
            S("HTTPSampler.concurrentPool", "6"),
            S("HTTPSampler.connect_timeout", "10000"),
            # > pool_timeout (10 dtk) & statement_timeout (15 dtk) aplikasi, supaya 503/504 sempat terlihat
            S("HTTPSampler.response_timeout", "30000"),
        )
    )


def headers(name, hdrs):
    cp = ET.Element("collectionProp", name="HeaderManager.headers")
    for k, v in hdrs.items():
        h = ET.SubElement(cp, "elementProp", name="", elementType="Header")
        h.extend([S("Header.name", k), S("Header.value", v)])
    return T(el("HeaderManager", "HeaderPanel", "HeaderManager", name, cp))


def auth_header():
    return headers("Header Authorization", {"Authorization": "Bearer ${TOKEN}"})


def csv_data(name, filename, variable_names):
    return T(
        el(
            "CSVDataSet", "TestBeanGUI", "CSVDataSet", name,
            S("delimiter", ","),
            S("fileEncoding", "UTF-8"),
            S("filename", "${DATA_DIR}/" + filename),
            B("ignoreFirstLine", True),
            B("quotedData", False),
            B("recycle", True),
            S("shareMode", "shareMode.all"),
            B("stopThread", False),
            S("variableNames", variable_names),
        )
    )


def http(name, method, path, body=None, timeout_ms=None, kids=()):
    props = []
    if body is not None:
        props += [B("HTTPSampler.postBodyRaw", True), _raw_body(body)]
    else:
        props.append(_empty_args())
    props += [
        S("HTTPSampler.domain", ""),
        S("HTTPSampler.port", ""),
        S("HTTPSampler.protocol", ""),
        S("HTTPSampler.contentEncoding", ""),
        S("HTTPSampler.path", path),
        S("HTTPSampler.method", method),
        B("HTTPSampler.follow_redirects", True),
        B("HTTPSampler.auto_redirects", False),
        B("HTTPSampler.use_keepalive", True),
        B("HTTPSampler.DO_MULTIPART_POST", False),
        S("HTTPSampler.embedded_url_re", ""),
        S("HTTPSampler.connect_timeout", ""),
        S("HTTPSampler.response_timeout", timeout_ms or ""),
    ]
    return T(el("HTTPSamplerProxy", "HttpTestSampleGui", "HTTPSamplerProxy", name, *props), *kids)


def assert_code(pattern, name=None):
    """Response Assertion pada kode respons (regex, cocok penuh).

    assume_success=True ("Ignore Status") penting: tanpa itu JMeter tetap menganggap
    409/400 sebagai gagal walaupun assertion lolos.
    """
    cp = ET.Element("collectionProp", name="Asserion.test_strings")  # ejaan "Asserion" memang bawaan JMeter
    cp.append(S(str(zlib.crc32(pattern.encode())), pattern))
    return T(
        el(
            "ResponseAssertion", "AssertionGui", "ResponseAssertion", name or f"Kode respons {pattern}",
            cp,
            S("Assertion.custom_message", ""),
            S("Assertion.test_field", "Assertion.response_code"),
            B("Assertion.assume_success", True),
            I("Assertion.test_type", 1),  # 1 = Matches
        )
    )


def json_extract(ref, expr, default):
    return T(
        el(
            "JSONPostProcessor", "JSONPostProcessorGui", "JSONPostProcessor", f"Ambil {ref}",
            S("JSONPostProcessor.referenceNames", ref),
            S("JSONPostProcessor.jsonPathExprs", expr),
            S("JSONPostProcessor.match_numbers", "1"),
            S("JSONPostProcessor.defaultValues", default),
        )
    )


def code_extract(ref):
    return T(
        el(
            "RegexExtractor", "RegexExtractorGui", "RegexExtractor", f"Kode respons -> {ref}",
            S("RegexExtractor.useHeaders", "code"),
            S("RegexExtractor.refname", ref),
            S("RegexExtractor.regex", "(\\d+)"),
            S("RegexExtractor.template", "$1$"),
            S("RegexExtractor.default", "0"),
            S("RegexExtractor.match_number", "1"),
        )
    )


def if_ctrl(name, condition, *kids):
    return T(
        el(
            "IfController", "IfControllerPanel", "IfController", name,
            S("IfController.condition", condition),
            B("IfController.evaluateAll", False),
            B("IfController.useExpression", True),
        ),
        *kids,
    )


def once_only(name, *kids):
    return T(el("OnceOnlyController", "OnceOnlyControllerGui", "OnceOnlyController", name), *kids)


def pause(ms, name="Jeda"):
    return T(
        el(
            "TestAction", "TestActionGui", "TestAction", name,
            I("ActionProcessor.action", 1),  # 1 = pause
            I("ActionProcessor.target", 0),
            S("ActionProcessor.duration", ms),
        )
    )


def think_time():
    return pause("${__Random(500,1500)}", "Think time 0,5-1,5 dtk")


def sync_timer(name="Kirim serentak"):
    return T(
        el(
            "SyncTimer", "TestBeanGUI", "SyncTimer", name,
            S("groupSize", "${__P(USERS,300)}"),
            S("timeoutInMs", "${__P(SYNC_TIMEOUT_MS,45000)}"),
        )
    )


def thread_group(kind, name, threads, ramp, loops, duration=None, on_error="continue", kids=()):
    tag, gui = {
        "main": ("ThreadGroup", "ThreadGroupGui"),
        "setup": ("SetupThreadGroup", "SetupThreadGroupGui"),
        "teardown": ("PostThreadGroup", "PostThreadGroupGui"),
    }[kind]
    lc = ET.Element(
        "elementProp",
        name="ThreadGroup.main_controller",
        elementType="LoopController",
        guiclass="LoopControlPanel",
        testclass="LoopController",
        testname="Loop Controller",
        enabled="true",
    )
    lc.extend([B("LoopController.continue_forever", False), S("LoopController.loops", loops)])
    e = el(
        tag, gui, tag, name,
        S("ThreadGroup.on_sample_error", on_error),
        lc,
        S("ThreadGroup.num_threads", threads),
        S("ThreadGroup.ramp_time", ramp),
        B("ThreadGroup.scheduler", duration is not None),
        S("ThreadGroup.duration", duration or ""),
        S("ThreadGroup.delay", ""),
        B("ThreadGroup.delayedStart", False),
        B("ThreadGroup.same_user_on_next_iteration", True),
    )
    return T(e, *kids)


def test_plan(name, comments, variables, kids):
    tp = el(
        "TestPlan", "TestPlanGui", "TestPlan", name,
        S("TestPlan.comments", comments),
        B("TestPlan.functional_mode", False),
        B("TestPlan.tearDown_on_shutdown", True),
        B("TestPlan.serialize_threadgroups", False),
    )
    args = ET.SubElement(
        tp, "elementProp",
        name="TestPlan.user_defined_variables", elementType="Arguments",
        guiclass="ArgumentsPanel", testclass="Arguments", testname="User Defined Variables", enabled="true",
    )
    cp = ET.SubElement(args, "collectionProp", name="Arguments.arguments")
    for k, v in variables.items():
        a = ET.SubElement(cp, "elementProp", name=k, elementType="Argument")
        a.extend([S("Argument.name", k), S("Argument.value", v), S("Argument.metadata", "=")])
    tp.append(S("TestPlan.user_define_classpath", ""))
    return T(tp, *kids)


def write(plan, filename):
    root = ET.Element("jmeterTestPlan", version="1.2", properties="5.0", jmeter=JMETER_VERSION)
    h = ET.SubElement(root, "hashTree")
    plan.render_into(h)
    ET.indent(root, space="  ")
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / filename
    path.write_text('<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n", encoding="utf-8")
    print("ditulis", path)


# --------------------------------------------------------------------------
# Bagian umum antar test plan
# --------------------------------------------------------------------------
def base_vars(**extra):
    v = {
        "HOST": "${__P(HOST,localhost)}",
        "PORT": "${__P(PORT,8000)}",
        "ADMIN_TOKEN": "${__P(ADMIN_TOKEN,siakad-admin)}",
        "DATA_DIR": "${__P(DATA_DIR,../data)}",
        # off = kondisi normal | before = skenario ON | after = skenario ON + FIX
        "MODE": "${__P(MODE,off)}",
        # KEEP=true: skenario dibiarkan ON setelah test (mis. untuk melihat alert/agen)
        "KEEP": "${__P(KEEP,false)}",
        "SETTLE_MS": "${__P(SETTLE_MS,5000)}",
    }
    v.update(extra)
    return v


def common_children():
    return [
        http_defaults(),
        headers("Header JSON", {"Content-Type": "application/json", "Accept": "application/json"}),
    ]


def admin_call(name, path, body=None, timeout_ms="180000"):
    # CREATE INDEX (mode FIX skenario 1) di 2 juta baris bisa lama -> timeout longgar
    return http(name, "POST", path, body, timeout_ms, kids=[assert_code("200")])


def setup_group(scenario=None, on_body=None):
    kids = [
        headers("Header admin", {"X-Admin-Token": "${ADMIN_TOKEN}"}),
        admin_call("ADMIN reset semua skenario", "/admin/reset"),
        admin_call("ADMIN reset statistik pg_stat_statements", "/admin/stats/reset"),
    ]
    if scenario:
        kids.append(
            if_ctrl(
                "Jika MODE=before/after: nyalakan skenario",
                MODE_ON,
                admin_call(f"ADMIN {scenario} ON", f"/admin/scenario/{scenario}/on", on_body or "{}"),
            )
        )
        kids.append(
            if_ctrl(
                "Jika MODE=after: aktifkan perbaikan",
                MODE_AFTER,
                admin_call(f"ADMIN {scenario} FIX ON", f"/admin/scenario/{scenario}/fix/on"),
            )
        )
    kids.append(pause("${SETTLE_MS}", "Tunggu kondisi DB stabil"))
    # gagal di setUp (mis. token admin salah) -> hentikan seluruh test
    return thread_group("setup", "setUp · siapkan kondisi", "1", "0", "1", on_error="stoptest", kids=kids)


def teardown_group(scenario=None, reset_war=False):
    kids = [headers("Header admin", {"X-Admin-Token": "${ADMIN_TOKEN}"})]
    if scenario:
        kids.append(
            if_ctrl(
                "Jika MODE bukan off dan KEEP=false: matikan skenario",
                MODE_TEARDOWN,
                admin_call(f"ADMIN {scenario} OFF", f"/admin/scenario/{scenario}/off"),
            )
        )
    if reset_war:
        kids.append(admin_call("ADMIN kosongkan kelas war KRS", "/admin/krs-war/reset"))
    if len(kids) == 1:
        return None
    return thread_group("teardown", "tearDown · pulihkan", "1", "0", "1", kids=kids)


def login(name="POST /api/auth/login"):
    return http(
        name, "POST", "/api/auth/login",
        '{"username": "${nim}", "password": "${password}"}',
        kids=[json_extract("TOKEN", "$.access_token", "NO_TOKEN"), assert_code("200")],
    )


def get_auth(name, path, code="200", extra=()):
    return http(name, "GET", path, kids=[auth_header(), assert_code(code), *extra])


# --------------------------------------------------------------------------
# 01 · Baseline
# --------------------------------------------------------------------------
def plan_baseline():
    flow = [
        csv_data("CSV war.csv (nim,password,kelas_id)", "war.csv", "nim,password,kelas_id"),
        login(),
        if_ctrl(
            "Jika login berhasil",
            TOKEN_OK,
            get_auth("GET /api/jadwal", "/api/jadwal"),
            get_auth("GET /api/kelas?q=MKU901", "/api/kelas?q=MKU901"),
            http(
                "POST /api/krs", "POST", "/api/krs", '{"kelas_id": ${kelas_id}}',
                # 201 sukses; 400/409 = penolakan bisnis (SKS penuh/bentrok/kelas penuh), bukan error sistem
                kids=[auth_header(), code_extract("KRS_CODE"), assert_code("201|400|409")],
            ),
            if_ctrl(
                "Jika KRS berhasil: batalkan agar kuota kelas tidak habis",
                KRS_201,
                http(
                    "DELETE /api/krs/{kelas_id}", "DELETE", "/api/krs/${kelas_id}",
                    kids=[auth_header(), assert_code("200")],
                ),
            ),
        ),
        think_time(),
    ]
    main = thread_group(
        "main", "Mahasiswa · login -> jadwal -> ambil KRS",
        "${__P(USERS,50)}", "${__P(RAMP,30)}", "-1", duration="${__P(DURATION,300)}", kids=flow,
    )
    desc = (
        "BASELINE (kondisi normal, semua skenario OFF). Alur tiap iterasi = satu sesi mahasiswa baru (baris CSV berikutnya): "
        "login -> jadwal -> lihat kelas -> ambil KRS kelas MKU901-A -> batalkan KRS. "
        "Parameter: -JUSERS=50 -JRAMP=30 -JDURATION=300 -JHOST -JPORT -JADMIN_TOKEN -JDATA_DIR. "
        "Data: data/war.csv. Hasil jadi pembanding p95/throughput/error % untuk plan lain."
    )
    return test_plan("SIAKAD · 01 Baseline", desc, base_vars(), [*common_children(), setup_group(), main])


# --------------------------------------------------------------------------
# 02 · Skenario 1 - missing index
# --------------------------------------------------------------------------
def plan_s1():
    flow = [
        csv_data("CSV mahasiswa.csv (nim,password)", "mahasiswa.csv", "nim,password"),
        csv_data("CSV search.csv (q)", "search.csv", "q"),
        once_only("Login sekali per user", login()),
        if_ctrl(
            "Jika login berhasil",
            TOKEN_OK,
            get_auth(
                "GET /api/mahasiswa?q=", "/api/mahasiswa?q=${q}",
                extra=[json_extract("FOUND_NIM", "$[0].nim", "${nim}")],
            ),
            get_auth("GET /api/mahasiswa/{nim}/transkrip", "/api/mahasiswa/${FOUND_NIM}/transkrip"),
        ),
        think_time(),
    ]
    main = thread_group(
        "main", "Pengguna cari mahasiswa & transkrip",
        "${__P(USERS,100)}", "${__P(RAMP,30)}", "-1", duration="${__P(DURATION,300)}", kids=flow,
    )
    desc = (
        "SKENARIO 1 · missing_index. 100 user mencari mahasiswa (nama/NIM) lalu membuka transkrip selama 5 menit. "
        "MODE=off normal | before = index di-DROP | after = index dibuat ulang (FIX). "
        "Parameter: -JMODE -JUSERS=100 -JRAMP=30 -JDURATION=300 -JKEEP=false. Data: mahasiswa.csv, search.csv."
    )
    return test_plan(
        "SIAKAD · 02 Skenario 1 missing_index", desc, base_vars(),
        [*common_children(), setup_group("missing_index", '{"workers": 0}'), main, teardown_group("missing_index")],
    )


# --------------------------------------------------------------------------
# 03 · Skenario 2 - war KRS
# --------------------------------------------------------------------------
def plan_s2():
    flow = [
        csv_data("CSV war.csv (nim,password,kelas_id)", "war.csv", "nim,password,kelas_id"),
        login(),
        http(
            "POST /api/krs (war kelas MKU901-A)", "POST", "/api/krs", '{"kelas_id": ${kelas_id}}',
            # 201 = dapat kursi (maks 40); 409 = kelas penuh -> hasil bisnis normal. 503/504 = gejala masalah.
            kids=[sync_timer(), auth_header(), assert_code("201|409")],
        ),
    ]
    main = thread_group(
        "main", "Mahasiswa berebut kelas MKU901-A",
        "${__P(USERS,300)}", "${__P(RAMP,10)}", "1", kids=flow,
    )
    desc = (
        "SKENARIO 2 · krs_war. 300 user login lalu menekan 'ambil KRS' di kelas yang sama secara serentak "
        "(Synchronizing Timer menahan semua thread sampai terkumpul). Kuota 40 -> maksimal 40 respons 201, sisanya 409. "
        "503/504/5xx dihitung error. MODE=off | before (SELECT ... FOR UPDATE + hold_ms) | after (UPDATE atomik). "
        "Parameter: -JMODE -JUSERS=300 -JRAMP=10 -JHOLD_MS=300 -JSYNC_TIMEOUT_MS=45000. Data: war.csv (>= USERS baris)."
    )
    return test_plan(
        "SIAKAD · 03 Skenario 2 krs_war", desc,
        base_vars(HOLD_MS="${__P(HOLD_MS,300)}"),
        [
            *common_children(),
            setup_group("krs_war", '{"workers": 0, "hold_ms": ${HOLD_MS}}'),
            main,
            teardown_group("krs_war", reset_war=True),
        ],
    )


# --------------------------------------------------------------------------
# 04 · Skenario 3 - connection exhaustion (spike)
# --------------------------------------------------------------------------
def plan_s3():
    flow = [
        csv_data("CSV mahasiswa.csv (nim,password)", "mahasiswa.csv", "nim,password"),
        login(),
        if_ctrl(
            "Jika login berhasil",
            TOKEN_OK,
            get_auth("GET /api/jadwal", "/api/jadwal"),
            get_auth("GET /api/kelas?q=MKU", "/api/kelas?q=MKU"),
        ),
        pause("${__Random(500,1000)}", "Think time 0,5-1 dtk"),
    ]
    main = thread_group(
        "main", "Spike pengguna (tiap request membuka koneksi baru saat ON)",
        "${__P(USERS,500)}", "${__P(RAMP,30)}", "-1", duration="${__P(DURATION,180)}", kids=flow,
    )
    desc = (
        "SKENARIO 3 · connection_exhaustion. Spike 500 user dalam 30 dtk, lalu bertahan sampai DURATION. "
        "Saat ON tiap request membuka koneksi baru tanpa pool dan menahannya LEAK_SECONDS -> too many clients (503). "
        "MODE=off | before | after (kembali ke pool). "
        "Parameter: -JMODE -JUSERS=500 -JRAMP=30 -JDURATION=180 -JLEAK_SECONDS=60. Data: mahasiswa.csv. "
        "Catatan: saat koneksi penuh, postgres_exporter ikut gagal konek -> metrik kosong sesaat (wajar)."
    )
    return test_plan(
        "SIAKAD · 04 Skenario 3 connection_exhaustion", desc,
        base_vars(LEAK_SECONDS="${__P(LEAK_SECONDS,60)}"),
        [
            *common_children(),
            setup_group("connection_exhaustion", '{"workers": 0, "leak_seconds": ${LEAK_SECONDS}}'),
            main,
            teardown_group("connection_exhaustion"),
        ],
    )


if __name__ == "__main__":
    write(plan_baseline(), "01_baseline.jmx")
    write(plan_s1(), "02_s1_missing_index.jmx")
    write(plan_s2(), "03_s2_krs_war.jmx")
    write(plan_s3(), "04_s3_connection_exhaustion.jmx")
