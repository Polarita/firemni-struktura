// Testovací účet má přístup jen k výsledku přihlášení. Stav aplikací dokládají samostatné zkoušky.
package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"html/template"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

const cookieName = "__Host-polarita-test"

var page = template.Must(template.New("portal").Parse(`<!doctype html><html lang="cs"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Ředitelství Polarity</title><style>
:root{font:100%/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#0f172a;background:#f4f7fb}
*{box-sizing:border-box}body{margin:0}
header{padding:14px max(5vw,16px);background:#fff;border-bottom:1px solid #dbe4ef;display:flex;justify-content:space-between;align-items:center;font-weight:700;color:#0f172a}
main{max-width:960px;margin:24px auto 48px;padding:0 16px}
.hero{background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 100%);color:#fff;padding:20px 22px;border-radius:14px;margin-bottom:16px;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px}
.hero h1{margin:0 0 4px;font-size:24px;line-height:1.2}
.hero p{margin:0;color:#cbd5e1;font-size:14px}
.card{background:#fff;border:1px solid #dbe4ef;border-radius:14px;padding:18px 20px;margin-bottom:16px}
.card h2{margin:0 0 10px;font-size:16px;color:#1e3a8a}
.apps{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}
.tile{display:block;padding:12px 14px;border:1px solid #dbe4ef;border-radius:10px;text-decoration:none;color:#0f172a;background:#fbfdff;font-weight:600;font-size:14px}
.tile:hover{border-color:#0b5fff;background:#f0f6ff}
.btn{display:inline-block;padding:9px 15px;border-radius:9px;border:0;background:#2563eb;color:#fff;font-weight:600;font-size:14px;cursor:pointer;text-decoration:none}
.btn-sec{background:#e2e8f0;color:#0f172a}
label{display:block;margin:1rem 0 .3rem}input,button{font:inherit;padding:.65rem .8rem;border-radius:.3rem}input{width:100%;border:1px solid #cbd5e1}button{background:#15555c;color:#fff;border:0;cursor:pointer}small{color:#475569}
</style><header><span>Polarita s.r.o. · Ředitelství</span>{{if .Signed}}<form method="post" action="/odhlasit" style="margin:0"><button class="btn btn-sec" style="margin:0;padding:6px 12px">Odhlásit se</button></form>{{end}}</header><main>{{if .Signed}}<div class="hero"><div><h1>Ředitelství Polarity</h1><p>{{if .Jednatel}}Přihlášen: <strong>{{.Jednatel}}</strong> · Role: jednatel (STAT-1001 · klapka 1001){{else}}Přihlášen správce systému{{end}}</p></div><div style="display:flex;gap:8px;flex-wrap:wrap"><a class="btn" href="/muj-profil">Otevřít Kokpit jednatele (živý stav + pokyny CEO)</a><a class="btn" style="background:rgba(255,255,255,.15)" href="/muj-profil/telefon/seznam">Telefonní seznam</a></div></div><div class="card"><h2>Řízení, lidé a komunikace</h2><div class="apps">{{if .Decisions}}<a class="tile" href="{{.Decisions}}">Fronta schvalování Decisions</a>{{end}}{{if .Paperclip}}<a class="tile" href="{{.Paperclip}}">Řízení firmy (Paperclip · 20 ai)</a>{{end}}{{if .Chat}}<a class="tile" href="{{.Chat}}">Týmový chat Zulip</a>{{end}}{{if .Tasks}}<a class="tile" href="{{.Tasks}}">Úkolovník Vikunja</a>{{end}}<a class="tile" href="/muj-profil">Osobní profily, Linphone QR &amp; nástup</a><a class="tile" href="/muj-profil/telefon/seznam">Firemní telefonní seznam (4místný + PDF)</a></div></div><div class="card"><h2>Zakázky, provoz a archiv</h2><div class="apps">{{if .Metadata}}<a class="tile" href="/lhutnik-test/spisy">Spisy zakázek</a><a class="tile" href="/lhutnik-test/">Lhůtník &amp; revize</a>{{end}}{{if .Archiv}}<a class="tile" href="{{.Archiv}}">Dokumentový archiv Paperless</a>{{end}}{{if .Vault}}<a class="tile" href="{{.Vault}}">Znalostní paměť (Vault)</a>{{end}}{{if .Traccar}}<a class="tile" href="{{.Traccar}}">GPS flotila Traccar</a>{{end}}<a class="tile" href="/konfigurator">Konfigurátor Elektro Správa</a></div></div><div class="card"><h2>Obchod, weby a zákazníci</h2><div class="apps">{{if .Web}}<a class="tile" href="/web-test/">Firemní web a ceník</a>{{end}}{{if .Obchod}}<a class="tile" href="{{.Obchod}}">E-shop (zákaznický pohled)</a>{{end}}{{if .Eshop}}<a class="tile" href="{{.Eshop}}">Administrace e-shopu &amp; WMS</a>{{end}}{{if .Akademie}}<a class="tile" href="{{.Akademie}}">Akademie Polarita (Moodle)</a>{{end}}{{if .Chatwoot}}<a class="tile" href="{{.Chatwoot}}">Zákaznická podpora Chatwoot</a>{{end}}{{if .Umami}}<a class="tile" href="{{.Umami}}">Webová analytika Umami</a>{{end}}</div></div><div class="card"><h2>IT, identita a bezpečnost</h2><div class="apps">{{if .Dohled}}<a class="tile" href="/dohled">Stav firemních služeb (Checkmk)</a>{{end}}<a class="tile" href="/hesla/">Správce hesel Vaultwarden</a><a class="tile" href="/identita/realms/polarita/account/">Můj účet (Keycloak / Passkey)</a><a class="tile" href="/identita/admin/polarita/console/">Správa uživatelů a kanceláří</a>{{if .Git}}<a class="tile" href="/git/user/oauth2/keycloak">Firemní Git (Gitea)</a>{{end}}</div></div>{{else}}<div class="card" style="max-width:420px;margin:6vh auto"><h1>Ředitelství Polarity</h1><p>Přihlášení do firemního systému</p>{{if .Error}}<p role="alert">{{.Error}}</p>{{end}}<form method="post" action="/prihlasit">{{if .Spis}}<input type="hidden" name="spis" value="{{.Spis}}">{{if .Kniha}}<input type="hidden" name="oddil" value="kniha">{{end}}{{end}}<label for="u">Jméno</label><input id="u" name="username" autocomplete="username" required><label for="p">Heslo</label><input id="p" name="password" type="password" autocomplete="current-password" required><button style="margin-top:12px">Přihlásit se</button></form></div>{{end}}</main></html>`))

const cestaDokladuAkademie = "/akademie-test/doklady/"
const slozkaDokladuAkademie = "/usr/local/share/polarita-akademie-doklady/"

var souborDokladuAkademie = regexp.MustCompile(`^[0-9a-f]{64}\.pdf$`)

const vzor = "/usr/local/share/predavaci-protokol-test.pdf"

var monitorFile = "/usr/local/share/polarita-dohled.json"

var monitorPage = template.Must(template.New("dohled").Parse(`<!doctype html>
<html lang="cs"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Stav služeb | Ředitelství Polarity</title>
<style>:root{font:105%/1.5 "Segoe UI",system-ui,sans-serif;color:#152a37;background:#f0f4f4}main{max-width:56rem;margin:4vh auto;padding:1rem}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:.55rem;border-bottom:1px solid #bdccce}caption{text-align:left;font-weight:600}a{color:#15555c}</style>
<main><a href="/prehled">Zpět na ředitelství</a><h1>Stav firemních služeb</h1>
<table><caption>Checkmk · polarita-hq</caption><thead><tr><th>Služba</th><th>Stav</th><th>Poslední měření (UTC)</th></tr></thead>
<tbody>{{range .}}<tr><td>{{.Name}}</td><td>{{.Status}}</td><td>{{.When}}</td></tr>{{end}}</tbody></table></main></html>`))

func showMonitor(w http.ResponseWriter) {
	raw, err := os.ReadFile(monitorFile)
	var rawMap map[string]json.RawMessage
	if err != nil || json.Unmarshal(raw, &rawMap) != nil || len(rawMap) == 0 {
		http.Error(w, "Výsledky Checkmk zatím nejsou dostupné.", http.StatusServiceUnavailable)
		return
	}
	isFresh := func(ts int64) bool {
		if ts <= 0 {
			return false
		}
		age := time.Since(time.Unix(ts, 0).UTC())
		return age >= -time.Minute && age <= 3*time.Minute
	}
	globalStale := false
	var meta struct {
		LivestatusOK *bool `json:"livestatus_ok"`
		Written      int64 `json:"zapsano"`
	}
	if metaRaw, ok := rawMap["_meta"]; !ok || json.Unmarshal(metaRaw, &meta) != nil || meta.LivestatusOK == nil || !*meta.LivestatusOK || !isFresh(meta.Written) {
		globalStale = true
	}
	type sampleEntry struct {
		State *int  `json:"stav"`
		Time  int64 `json:"cas"`
	}
	var coreCheck sampleEntry
	if coreRaw, ok := rawMap["Check_MK"]; !ok || json.Unmarshal(coreRaw, &coreCheck) != nil || coreCheck.State == nil || *coreCheck.State != 0 || !isFresh(coreCheck.Time) {
		globalStale = true
	}
	type row struct{ Name, Status, When string }
	rows := make([]row, 0, len(rawMap))
	states := []string{"V provozu", "Upozornění", "Výpadek", "Neznámý"}
	for name, entryRaw := range rawMap {
		if name == "_meta" || name == "Check_MK" {
			continue
		}
		var sample sampleEntry
		if json.Unmarshal(entryRaw, &sample) != nil {
			continue
		}
		status := "Čeká na aktuální měření"
		when := "Dosud neproběhlo"
		if sample.Time > 0 {
			measured := time.Unix(sample.Time, 0).UTC()
			when = measured.Format("02. 01. 2006 15:04:05")
			if !globalStale && isFresh(sample.Time) && sample.State != nil && *sample.State >= 0 && *sample.State < len(states) {
				status = states[*sample.State]
			}
		}
		rows = append(rows, row{strings.TrimPrefix(name, "Polarita "), status, when})
	}
	if len(rows) == 0 {
		http.Error(w, "Výsledky Checkmk zatím nejsou dostupné.", http.StatusServiceUnavailable)
		return
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].Name < rows[j].Name })
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	if err := monitorPage.Execute(w, rows); err != nil {
		log.Print("Přenos stavu služeb byl přerušen")
	}
}

type portal struct {
	jednatelSub string
	webRoot     string

	digest   [32]byte
	lock     sync.Mutex
	sessions map[string]time.Time
	failures []time.Time
}

func (p *portal) webDir() string {
	if p.webRoot != "" {
		return p.webRoot
	}
	return webRoot
}

const metadataPath = "/lhutnik-test/"

var cisloSpisu = regexp.MustCompile(`^POL-([1-9][0-9]{2}-)?[0-9]{4}-[0-9]{5}$`)

const metadataSocket = "/run/polarita-metadata.sock"

const metadataTimeout = 75 * time.Second

var metadataClient = privateClient(metadataSocket, metadataTimeout)
var sanonyClient = privateClient("/run/polarita-sanony.sock", 5*time.Minute)

func privateClient(socket string, timeout time.Duration) *http.Client {
	return &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		}},
		CheckRedirect: func(req *http.Request, via []*http.Request) error { return http.ErrUseLastResponse },
	}
}

var prijemPath = regexp.MustCompile(`^api/sanony/(POL-[0-9]{4}-[0-9]{5}/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$`)

func prijmiSanon(w http.ResponseWriter, r *http.Request, path string) {
	const limit = 64 << 20
	if r.Method != http.MethodPut {
		http.Error(w, "Nepodporovaná metoda", http.StatusMethodNotAllowed)
		return
	}
	if r.ContentLength <= 0 || r.ContentLength > limit {
		http.Error(w, "Zvolte neprázdné PDF do 64 MiB.", http.StatusRequestEntityTooLarge)
		return
	}
	if r.Header.Get("Content-Type") != "application/pdf" {
		http.Error(w, "Očekáván soubor PDF.", http.StatusUnsupportedMediaType)
		return
	}
	ctl := http.NewResponseController(w)
	until := time.Now().Add(5 * time.Minute)
	ctl.SetReadDeadline(until)
	ctl.SetWriteDeadline(until.Add(10 * time.Second))
	req, err := http.NewRequestWithContext(r.Context(), http.MethodPut, "http://localhost/"+path, http.MaxBytesReader(w, r.Body, limit))
	if err != nil {
		http.Error(w, "Neplatný požadavek", http.StatusBadRequest)
		return
	}
	req.ContentLength = r.ContentLength
	req.Header.Set("Content-Type", "application/pdf")
	res, err := sanonyClient.Do(req)
	if err != nil {
		http.Error(w, "Příjem je dočasně nedostupný.", http.StatusServiceUnavailable)
		return
	}
	defer res.Body.Close()
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(res.StatusCode)
	io.CopyN(w, res.Body, 4096)
}

func (p *portal) metadata(w http.ResponseWriter, r *http.Request, signed bool) {
	if signed {
		p.serveMetadata(w, r)
		return
	}
	if r.Method == http.MethodGet {
		if spis := r.URL.Query().Get("spis"); r.URL.Path == metadataPath+"spisy" && cisloSpisu.MatchString(spis) {
			http.Redirect(w, r, "/"+odkazSpisu(spis, r.URL.Query().Get("oddil") == "kniha"), http.StatusSeeOther)
			return
		}
		http.Redirect(w, r, "/", http.StatusSeeOther)
	} else {
		http.Error(w, "Přihlaste se do ředitelství.", http.StatusUnauthorized)
	}
}

func (p *portal) serveMetadata(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		if r.Method != http.MethodPost && r.Method != http.MethodPut {
			http.Error(w, "Nepodporovaná metoda", http.StatusMethodNotAllowed)
			return
		}
		if r.Header.Get("Origin") != "https://"+r.Host {
			http.Error(w, "Cizí původ požadavku", http.StatusForbidden)
			return
		}
	}
	path := strings.TrimPrefix(r.URL.EscapedPath(), metadataPath)
	if match := prijemPath.FindStringSubmatch(path); match != nil {
		prijmiSanon(w, r, match[1])
		return
	}
	targetURL := "http://localhost/" + path
	if r.URL.RawQuery != "" {
		targetURL += "?" + r.URL.RawQuery
	}
	req, err := http.NewRequestWithContext(r.Context(), r.Method, targetURL, nil)
	if err != nil {
		http.Error(w, "Neplatná cesta", http.StatusBadRequest)
		return
	}
	if r.Method != http.MethodGet {
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 1<<20))
		if err != nil {
			http.Error(w, "Neplatné tělo", http.StatusBadRequest)
			return
		}
		req.Body = io.NopCloser(bytes.NewReader(body))
		req.ContentLength = int64(len(body))
		req.Header.Set("Content-Type", r.Header.Get("Content-Type"))
		if tag := r.Header.Get("If-Match"); tag != "" {
			req.Header.Set("If-Match", tag)
		}
	}
	// Čas pro zápis odpovědi zahrnuje i čekání na lokální databázi.
	http.NewResponseController(w).SetWriteDeadline(time.Now().Add(metadataTimeout + 10*time.Second))
	res, err := metadataClient.Do(req)
	if err != nil {
		http.Error(w, "Lhůtník je dočasně nedostupný.", http.StatusServiceUnavailable)
		return
	}
	defer res.Body.Close()
	if r.Method == http.MethodGet && (strings.HasPrefix(path, "api/spisy/") || strings.HasPrefix(path, "api/kniha/") || strings.HasPrefix(path, "api/sanony/")) {
		if url := archiveURL(); url != "" {
			w.Header().Set("X-Polarita-Archiv", url)
		}
	}
	for _, name := range []string{"Content-Type", "ETag"} {
		if value := res.Header.Get(name); value != "" {
			w.Header().Set(name, value)
		}
	}
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
	w.WriteHeader(res.StatusCode)
	io.Copy(w, res.Body)
}

// Veřejné GDPR-safe ověření platnosti osvědčení Elektro Akademie (pouze GET /overeni a /api/overeni/*, bez PII).
func (p *portal) metadataPublic(w http.ResponseWriter, r *http.Request) {
	targetURL := "http://metadata" + r.URL.Path
	if r.URL.RawQuery != "" {
		targetURL += "?" + r.URL.RawQuery
	}
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, targetURL, nil)
	if err != nil {
		http.Error(w, "Neplatná cesta", http.StatusBadRequest)
		return
	}
	http.NewResponseController(w).SetWriteDeadline(time.Now().Add(metadataTimeout + 5*time.Second))
	res, err := metadataClient.Do(req)
	if err != nil {
		http.Error(w, "Ověření osvědčení je dočasně nedostupné.", http.StatusServiceUnavailable)
		return
	}
	defer res.Body.Close()
	if ct := res.Header.Get("Content-Type"); ct != "" {
		w.Header().Set("Content-Type", ct)
	}
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
	w.WriteHeader(res.StatusCode)
	io.Copy(w, res.Body)
}

const archiveFile = "/usr/local/share/polarita-paperless-url"

var akademieAddress = regexp.MustCompile(`^https://[a-z0-9.-]+\.ts\.net:8451/my/$`)
var chatwootAddress = regexp.MustCompile(`^https://[a-z0-9.-]+\.ts\.net:8453/$`)
var traccarAddress = regexp.MustCompile(`^https://[a-z0-9.-]+\.ts\.net:8454/$`)
var eshopAddress = regexp.MustCompile(`^https://[a-z0-9.-]+\.ts\.net:8450/app/$`)
var umamiAddress = regexp.MustCompile(`^https://[a-z0-9.-]+\.ts\.net:8449/$`)

var archiveAddress = regexp.MustCompile(`^https://[a-z0-9.-]+\.ts\.net:8448/$`)

func archiveURL() string {
	address, _ := os.ReadFile(archiveFile)
	url := strings.TrimSpace(string(address))
	if archiveAddress.MatchString(url) {
		return url
	}
	return ""
}

const webRoot = "/usr/local/share/polarita-web/current"

// Úplný manifest 30 ověřených souborů sestavení Astro (18 HTML stránek + 12 statických souborů; shodný s web/over.py, nález X08).
var webPreviewPages = map[string]string{
	"":                               "index.html",
	"sluzby":                         "sluzby/index.html",
	"projekce-a-revize":              "projekce-a-revize/index.html",
	"rozvadece":                      "rozvadece/index.html",
	"elektromobilita-dlm":            "elektromobilita-dlm/index.html",
	"akademie":                       "akademie/index.html",
	"akademie/poucena":               "akademie/poucena/index.html",
	"akademie/elektrotechnik-e2a":    "akademie/elektrotechnik-e2a/index.html",
	"akademie/vedouci-elektrotechnik": "akademie/vedouci-elektrotechnik/index.html",
	"akademie/trenazer-rt":           "akademie/trenazer-rt/index.html",
	"o-nas":                          "o-nas/index.html",
	"faq":                            "faq/index.html",
	"clanky":                         "clanky/index.html",
	"clanky/wallboxy-svj-dlm":        "clanky/wallboxy-svj-dlm/index.html",
	"clanky/revize-svj-odpovednost":  "clanky/revize-svj-odpovednost/index.html",
	"prevzeti-sanonu":                "prevzeti-sanonu/index.html",
	"kalkulacka-svj":                 "kalkulacka-svj/index.html",
	"obchod":                         "obchod/index.html",
}

var webPreviewAssets = map[string]string{
	"llms.txt":                            "llms.txt",
	"llms-full.txt":                       "llms-full.txt",
	"sitemap.xml":                         "sitemap.xml",
	"robots.txt":                          "robots.txt",
	"souhlas.js":                          "souhlas.js",
	"reklama-test.js":                     "reklama-test.js",
	"obchod/nakup.js":                     "obchod/nakup.js",
	"brand/polarita-logo.jpg":             "brand/polarita-logo.jpg",
	"brand/polarita-logo-stinovane.jpg":   "brand/polarita-logo-stinovane.jpg",
	"brand/polarita-logo-bw.jpg":          "brand/polarita-logo-bw.jpg",
	"brand/polarita-logo-bw-stinovane.jpg": "brand/polarita-logo-bw-stinovane.jpg",
	"brand/polarita-logo-ohen.jpg":        "brand/polarita-logo-ohen.jpg",
}

func resolveWebPreviewFile(reqPath string) (string, bool) {
	if reqPath == "/web-test" || reqPath == "/web-test/" {
		return "index.html", true
	}
	var rel string
	if strings.HasPrefix(reqPath, "/web-test/") {
		rel = strings.TrimPrefix(reqPath, "/web-test/")
	} else if reqPath != "/" && strings.HasPrefix(reqPath, "/") {
		rel = strings.TrimPrefix(reqPath, "/")
	} else {
		return "", false
	}
	if strings.Contains(rel, "..") || strings.Contains(rel, "\\") {
		return "", false
	}
	if asset, ok := webPreviewAssets[rel]; ok {
		return asset, true
	}
	trimmed := strings.TrimSuffix(rel, "/")
	trimmed = strings.TrimSuffix(trimmed, "/index.html")
	if trimmed == "index.html" && strings.HasPrefix(reqPath, "/web-test/") {
		return "index.html", true
	}
	if pageFile, ok := webPreviewPages[trimmed]; ok {
		if trimmed == "" && !strings.HasPrefix(reqPath, "/web-test/") {
			return "", false
		}
		return pageFile, true
	}
	return "", false
}

// Do přihlášení se přenáší jen ověřené číslo spisu a známý oddíl.
func odkazSpisu(spis string, kniha bool) string {
	odkaz := "?spis=" + spis
	if kniha {
		odkaz += "&oddil=kniha"
	}
	return odkaz
}

type portalView struct {
	Jednatel string

	Akademie  string
	Komise    string
	Eshop     string
	Obchod    string
	Umami     string
	Web       bool
	Archiv    string
	Spis      string
	Kniha     bool
	Tasks     string
	Vault     string
	Paperclip string
	Decisions string
	Chat      string
	Chatwoot  string
	Traccar   string
	Dohled    bool
	Metadata  bool
	Git       bool
	Vzor      bool
	Signed    bool
	Error     string
}

func overview(root string) portalView {
	_, webErr := os.Stat(root + "/index.html")
	_, vzorErr := os.Stat(vzor)
	_, monitorErr := os.Stat(monitorFile)
	metadataInfo, metadataErr := os.Stat(metadataSocket)
	_, gitErr := os.Stat("/usr/local/share/polarita-gitea-oidc.ok")
	tasks, _ := os.ReadFile("/usr/local/share/polarita-vikunja-url")
	vaultURL, _ := os.ReadFile("/usr/local/share/polarita-silverbullet-url")
	chat, _ := os.ReadFile("/usr/local/share/polarita-zulip-url")
	orchestrator, _ := os.ReadFile("/usr/local/share/polarita-paperclip-url")
	decisions, _ := os.ReadFile("/usr/local/share/polarita-decisions-url")
	umami, _ := os.ReadFile("/usr/local/share/polarita-umami-url")
	umamiURL := strings.TrimSpace(string(umami))
	if !umamiAddress.MatchString(umamiURL) {
		umamiURL = ""
	}
	akademie, _ := os.ReadFile("/usr/local/share/polarita-akademie-url")
	akademieURL := strings.TrimSpace(string(akademie))
	if !akademieAddress.MatchString(akademieURL) {
		akademieURL = ""
	}
	chatwoot, _ := os.ReadFile("/usr/local/share/polarita-chatwoot-url")
	chatwootURL := strings.TrimSpace(string(chatwoot))
	if !chatwootAddress.MatchString(chatwootURL) {
		chatwootURL = ""
	}
	traccar, _ := os.ReadFile("/usr/local/share/polarita-traccar-url")
	traccarURL := strings.TrimSpace(string(traccar))
	if !traccarAddress.MatchString(traccarURL) {
		traccarURL = ""
	}
	eshop, _ := os.ReadFile("/usr/local/share/polarita-medusa-url")
	eshopURL := strings.TrimSpace(string(eshop))
	if !eshopAddress.MatchString(eshopURL) {
		eshopURL = ""
	}
	obchodURL := ""
	if eshopURL != "" {
		if _, err := os.Stat("/usr/local/share/polarita-obchod-overen"); err == nil {
			obchodURL = strings.TrimSuffix(eshopURL, "/app/") + "/obchod/"
		}
	}
	komise := ""
	if index, err := os.ReadFile(slozkaDokladuAkademie + "komise"); err == nil {
		if soubor := strings.TrimSpace(string(index)); souborDokladuAkademie.MatchString(soubor) {
			komise = cestaDokladuAkademie + soubor
		}
	}
	return portalView{Komise: komise, Akademie: akademieURL, Obchod: obchodURL, Eshop: eshopURL, Umami: umamiURL, Web: webErr == nil, Archiv: archiveURL(), Tasks: strings.TrimSpace(string(tasks)), Vault: strings.TrimSpace(string(vaultURL)), Metadata: metadataErr == nil && metadataInfo.Mode()&os.ModeSocket != 0, Decisions: strings.TrimSpace(string(decisions)), Paperclip: strings.TrimSpace(string(orchestrator)), Chat: strings.TrimSpace(string(chat)), Chatwoot: chatwootURL, Traccar: traccarURL, Dohled: monitorErr == nil, Signed: true, Vzor: vzorErr == nil, Git: gitErr == nil}
}

func (p *portal) login(username, password, previous string) (string, int) {
	p.lock.Lock()
	defer p.lock.Unlock()
	now := time.Now()
	for token, end := range p.sessions {
		if !end.After(now) {
			delete(p.sessions, token)
		}
	}
	for len(p.failures) > 0 && now.Sub(p.failures[0]) > time.Minute {
		p.failures = p.failures[1:]
	}
	if len(p.failures) >= 10 {
		return "", http.StatusTooManyRequests
	}
	digest := sha256.Sum256([]byte(password))
	if subtle.ConstantTimeCompare(digest[:], p.digest[:]) != 1 || username != "spravce" {
		p.failures = append(p.failures, now)
		return "", http.StatusUnauthorized
	}
	var b [32]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", http.StatusInternalServerError
	}
	token := hex.EncodeToString(b[:])
	delete(p.sessions, previous)
	p.sessions[token] = now.Add(2 * time.Hour)
	return token, http.StatusOK
}

var vstupJednatele = template.Must(template.New("vstup").Parse(`<!doctype html><html lang="cs"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Polarita s.r.o. · Firemní portál</title><style>body{font:100%/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#0f172a;background:#f4f7fb;margin:0}main{max-width:480px;margin:11vh auto;padding:0 16px}.card{background:#fff;border:1px solid #dbe4ef;border-radius:16px;padding:28px 26px;box-shadow:0 4px 18px rgba(15,23,42,.06)}.tag{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700;background:#e0ecff;color:#1e3a8a;margin-bottom:10px}h1{margin:0 0 8px;font-size:26px;line-height:1.2}p{margin:0 0 18px;color:#475569;font-size:14.5px}.btn{display:block;text-align:center;background:#0b5fff;color:#fff;padding:12px 16px;border-radius:10px;font-weight:700;font-size:15px;text-decoration:none;margin-bottom:10px}.btn:hover{filter:brightness(.94)}.btn-sec{background:#f1f5f9;color:#0f172a;font-weight:600;font-size:14px}.foot{margin-top:16px;padding-top:12px;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;text-align:center}</style><main><div class="card"><div class="tag">Polarita s.r.o. · Interní portál</div><h1>Vítejte v Polaritě</h1><p>Jednotné přihlášení pro jednatele, zaměstnance i partnery. Po přihlášení se automaticky otevře vaše personalizovaná stránka (<code>/jmeno-prijmeni-cislo</code>).</p><a class="btn" href="/muj-profil">Přihlásit se firemním účtem (Keycloak SSO)</a><a class="btn btn-sec" href="{{.}}">Klasický rozcestník Ředitelství (/prehled)</a><div class="foot">IČO 14180324 · Přístup výhradně přes zabezpečenou síť Tailscale</div></div></main></html>`))

func (p *portal) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	personal := p.jednatelSub != ""
	landing := personal && r.URL.Path == "/vstup" && (r.Method == http.MethodGet || r.Method == http.MethodHead)
	if personal {
		// Tato větev běží jen na soukromém Unix socketu. Hlavičku se subjektem
		// nastaví OAuth2 Proxy po ověření identity.
		if !landing && r.Header.Get("X-Forwarded-User") != p.jednatelSub {
			http.Error(w, "Tento účet nemá přístup jednatele.", http.StatusForbidden)
			return
		}
	} else {
		peer, err := netip.ParseAddrPort(r.RemoteAddr)
		if err != nil || !(peer.Addr().IsLoopback() || peer.Addr() == netip.MustParseAddr("10.239.31.10")) {
			http.Error(w, "Přístup vede přes firemní proxy", http.StatusForbidden)
			return
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	formAction := "'self'"
	if personal {
		formAction += " https://auth.polarita.cz"
	}
	w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action "+formAction+"; frame-ancestors 'none'; base-uri 'none'")
	w.Header().Set("Referrer-Policy", "same-origin")
	if landing {
		next := "/prehled"
		if spis := r.URL.Query().Get("spis"); cisloSpisu.MatchString(spis) {
			next = metadataPath + "spisy" + odkazSpisu(spis, r.URL.Query().Get("oddil") == "kniha")
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		if err := vstupJednatele.Execute(w, next); err != nil {
			log.Print("Chyba při odesílání vstupní stránky")
		}
		return
	}
	if r.Method == "POST" && r.Header.Get("Origin") != "" && r.Header.Get("Origin") != "https://"+r.Host {
		http.Error(w, "Cizí původ požadavku", 403)
		return
	}
	if strings.HasPrefix(r.URL.Path, odberPrefix) {
		potvrzeniOdhlaseni(w, r)
		return
	}
	if (r.URL.Path == "/overeni" || strings.HasPrefix(r.URL.Path, "/api/overeni/")) && r.Method == http.MethodGet {
		p.metadataPublic(w, r)
		return
	}
	var token string
	signed := personal
	if !personal {
		if c, err := r.Cookie(cookieName); err == nil {
			token = c.Value
		}
		p.lock.Lock()
		signed = time.Now().Before(p.sessions[token])
		p.lock.Unlock()
	}
	if strings.HasPrefix(r.URL.Path, metadataPath) {
		p.metadata(w, r, signed)
		return
	}
	var view portalView
	switch {
	case r.URL.Path == "/" && r.Method == "GET":
		if spis := r.URL.Query().Get("spis"); cisloSpisu.MatchString(spis) {
			view.Spis = spis
			view.Kniha = r.URL.Query().Get("oddil") == "kniha"
			if signed {
				http.Redirect(w, r, metadataPath+"spisy"+odkazSpisu(spis, view.Kniha), http.StatusSeeOther)
				return
			}
		}
	case r.URL.Path == "/prehled" && r.Method == "GET":
		if !signed {
			http.Redirect(w, r, "/", http.StatusSeeOther)
			return
		}
	case r.URL.Path == "/dohled" && r.Method == "GET":
		if !signed {
			http.Redirect(w, r, "/", http.StatusSeeOther)
			return
		}
		showMonitor(w)
		return
	case strings.HasPrefix(r.URL.Path, cestaDokladuAkademie) && (r.Method == "GET" || r.Method == "HEAD"):
		if !signed {
			http.Redirect(w, r, "/", http.StatusSeeOther)
			return
		}
		file := strings.TrimPrefix(r.URL.Path, cestaDokladuAkademie)
		if !souborDokladuAkademie.MatchString(file) {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/pdf")
		w.Header().Set("Content-Disposition", `attachment; filename="akademie-`+file+`"`)
		http.ServeFile(w, r, slozkaDokladuAkademie+file)
		return
	case r.URL.Path == "/vzory/predavaci-protokol.pdf" && r.Method == "GET":
		if !signed {
			http.Redirect(w, r, "/", http.StatusSeeOther)
			return
		}
		w.Header().Set("Content-Type", "application/pdf")
		w.Header().Set("Content-Disposition", `attachment; filename="predavaci-protokol-test.pdf"`)
		http.ServeFile(w, r, vzor)
		return
	case (r.URL.Path == "/web-test/kalkulacka-svj/" || r.URL.Path == "/web-test/kalkulacka-svj/podklad.pdf" || r.URL.Path == "/kalkulacka-svj/" || r.URL.Path == "/kalkulacka-svj/podklad.pdf") && r.Method == http.MethodPost:
		if !signed {
			http.Error(w, "Přihlaste se do ředitelství.", http.StatusUnauthorized)
			return
		}
		kalkulackaSVJ(w, r)
		return
	case (r.URL.Path == "/web-test" || strings.HasPrefix(r.URL.Path, "/web-test/") || func() bool { _, ok := resolveWebPreviewFile(r.URL.Path); return ok }()) && (r.Method == "GET" || r.Method == "HEAD"):
		if !signed {
			http.Redirect(w, r, "/", http.StatusSeeOther)
			return
		}
		// Zpřístupni všechny veřejné soubory ověřeného sestavení Astro (manifest z web/over.py).
		name, ok := resolveWebPreviewFile(r.URL.Path)
		if !ok {
			http.NotFound(w, r)
			return
		}
		fullPath := filepath.Join(p.webDir(), filepath.FromSlash(name))
		info, err := os.Lstat(fullPath)
		if err != nil || !info.Mode().IsRegular() {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
		w.Header().Set("X-Robots-Tag", "noindex, nofollow")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		http.ServeFile(w, r, fullPath)
		return
	case r.URL.Path == "/konfigurator" && r.Method == "GET":
		if !signed {
			http.Redirect(w, r, "/", http.StatusSeeOther)
			return
		}
		w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
		http.ServeFile(w, r, "/usr/local/share/konfigurator.html")
		return
	case !personal && r.URL.Path == "/prihlasit" && r.Method == "POST":
		r.Body = http.MaxBytesReader(w, r.Body, 4096)
		if err := r.ParseForm(); err != nil {
			http.Error(w, "Chybný formulář", 400)
			return
		}
		if spis := r.PostForm.Get("spis"); cisloSpisu.MatchString(spis) {
			view.Spis = spis
			view.Kniha = r.PostForm.Get("oddil") == "kniha"
		}
		newToken, status := p.login(r.PostForm.Get("username"), r.PostForm.Get("password"), token)
		switch status {
		case http.StatusTooManyRequests:
			w.Header().Set("Retry-After", "60")
			http.Error(w, "Zkuste to za minutu.", status)
			return
		case http.StatusInternalServerError:
			http.Error(w, "Přihlášení selhalo", status)
			return
		case http.StatusUnauthorized:
			view.Error = "Jméno nebo heslo nesouhlasí."
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			w.WriteHeader(status)
		default:
			http.SetCookie(w, &http.Cookie{Name: cookieName, Value: newToken, Path: "/", Secure: true, HttpOnly: true, SameSite: http.SameSiteStrictMode, MaxAge: 7200})
			next := "/prehled"
			if view.Spis != "" {
				next = metadataPath + "spisy" + odkazSpisu(view.Spis, view.Kniha)
			}
			http.Redirect(w, r, next, http.StatusSeeOther)
			return
		}
	case r.URL.Path == "/odhlasit" && r.Method == "POST":
		if personal {
			if r.Header.Get("Origin") != "https://reditelstvi.polarita.cz" {
				http.Error(w, "Cizí původ požadavku", 403)
				return
			}
			params := url.Values{"client_id": {"reditelstvi-jednatel"}, "post_logout_redirect_uri": {"https://reditelstvi.polarita.cz/odhlaseno"}}
			end := "https://auth.polarita.cz/identita/realms/polarita/protocol/openid-connect/logout?" + params.Encode()
			http.Redirect(w, r, "/oauth2/sign_out?"+url.Values{"rd": {end}}.Encode(), http.StatusSeeOther)
			return
		}
		p.lock.Lock()
		delete(p.sessions, token)
		p.lock.Unlock()
		http.SetCookie(w, &http.Cookie{Name: cookieName, Path: "/", MaxAge: -1, Secure: true, HttpOnly: true, SameSite: http.SameSiteStrictMode})
		http.Redirect(w, r, "/", 303)
		return
	default:
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	if signed && r.Method == http.MethodGet {
		view = overview(p.webDir())
		if personal {
			view.Jednatel = r.Header.Get("X-Forwarded-Preferred-Username")
			if view.Jednatel == "" {
				view.Jednatel = "STAT-1001"
			}
		}
	}
	if err := page.Execute(w, view); err != nil {
		log.Print("Chyba při odesílání stránky")
	}
}

func osobniPortal() {
	raw, err := os.ReadFile("/etc/polarita-jednatel.sub")
	if err != nil {
		log.Fatal(err)
	}
	sub := strings.TrimSpace(string(raw))
	if !regexp.MustCompile(`^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$`).MatchString(sub) {
		log.Fatal("Chybný identifikátor jednatele")
	}
	const socket = "/run/polarita-jednatel/portal.sock"
	if err := os.Remove(socket); err != nil && !os.IsNotExist(err) {
		log.Fatal(err)
	}
	listener, err := net.Listen("unix", socket)
	if err != nil {
		log.Fatal(err)
	}
	if err = os.Chmod(socket, 0600); err != nil {
		log.Fatal(err)
	}
	server := &http.Server{Handler: &portal{jednatelSub: sub}, ReadTimeout: 8 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 8192}
	log.Fatal(server.Serve(listener))
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--jednatel" {
		osobniPortal()
		return
	}
	raw, err := os.ReadFile("/etc/polarita-test.sha256")
	if err != nil {
		log.Fatal(err)
	}
	b, err := hex.DecodeString(strings.TrimSpace(string(raw)))
	if err != nil || len(b) != 32 {
		log.Fatal("Neplatný otisk hesla")
	}
	p := &portal{sessions: make(map[string]time.Time)}
	copy(p.digest[:], b)
	server := &http.Server{Addr: "0.0.0.0:8080", Handler: p, ReadTimeout: 8 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 8192}
	log.Fatal(server.ListenAndServe())
}
