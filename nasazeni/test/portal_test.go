package main

import (
	"crypto/sha256"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// A client sending its login form slowly must not block another device's login page.
type slowForm struct {
	reading chan struct{}
	release chan struct{}
}

func (body *slowForm) Read([]byte) (int, error) {
	close(body.reading)
	<-body.release
	return 0, io.EOF
}

func TestSimultaneousLoginPage(t *testing.T) {
	p := &portal{sessions: make(map[string]time.Time)}
	body := &slowForm{make(chan struct{}), make(chan struct{})}
	slow := httptest.NewRequest(http.MethodPost, "/prihlasit", body)
	slow.RemoteAddr = "127.0.0.1:4000"
	slow.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	done := make(chan struct{})
	go func() {
		p.ServeHTTP(httptest.NewRecorder(), slow)
		close(done)
	}()
	defer func() { close(body.release); <-done }()
	select {
	case <-body.reading:
	case <-time.After(3 * time.Second):
		t.Fatal("Login handler did not start reading")
	}
	second := httptest.NewRequest(http.MethodGet, "/", nil)
	second.RemoteAddr = "127.0.0.1:4001"
	resp := httptest.NewRecorder()
	ready := make(chan struct{})
	go func() { p.ServeHTTP(resp, second); close(ready) }()
	select {
	case <-ready:
		if resp.Code != 200 || !strings.Contains(resp.Body.String(), "Přihlášení do firemního systému") {
			t.Fatal("Expected login page")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("One client blocked the other")
	}
}

func TestLoginRotationAndLimit(t *testing.T) {
	digest := sha256.Sum256([]byte("synthetic"))
	p := &portal{digest: digest, sessions: make(map[string]time.Time)}
	token, status := p.login("spravce", "synthetic", "")
	if token == "" || status != http.StatusOK {
		t.Fatal("First login failed")
	}
	next, status := p.login("spravce", "synthetic", token)
	if next == token || status != http.StatusOK || !p.sessions[token].IsZero() {
		t.Fatal("Session rotation failed")
	}
	for i := 0; i < 10; i++ {
		if _, status := p.login("spravce", "", ""); status != http.StatusUnauthorized {
			t.Fatal("Unexpected rejection status")
		}
	}
	if _, status := p.login("spravce", "synthetic", ""); status != http.StatusTooManyRequests {
		t.Fatal("Expected rate limit")
	}
}

func TestBookSurvivesLogin(t *testing.T) {
	const query = "spis=POL-2026-00008&oddil=kniha"
	p := &portal{digest: sha256.Sum256([]byte("synthetic")), sessions: make(map[string]time.Time)}
	visit := func(method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.RemoteAddr = "127.0.0.1:4000"
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		res := httptest.NewRecorder()
		p.ServeHTTP(res, req)
		return res
	}
	first := visit("GET", metadataPath+"spisy?"+query, "")
	if first.Code != 303 || first.Header().Get("Location") != "/?"+query {
		t.Fatal("Missing book in login redirect")
	}
	form := visit("GET", first.Header().Get("Location"), "")
	if form.Code != 200 || !strings.Contains(form.Body.String(), `name="oddil" value="kniha"`) {
		t.Fatal("Missing book in login form")
	}
	auth := visit("POST", "/prihlasit", query+"&username=spravce&password=synthetic")
	if auth.Code != 303 || auth.Header().Get("Location") != metadataPath+"spisy?"+query {
		t.Fatal("Login did not return to original book")
	}
}

func TestPersonalPortalUsesAssignedSubject(t *testing.T) {
	p := &portal{jednatelSub: "assigned-subject"}
	for _, tc := range []struct {
		subject, method, path string
		status                int
	}{
		{"", "GET", "/", 403},
		{"other-subject", "GET", "/", 403},
		{"assigned-subject", "GET", "/", 200},
		{"assigned-subject", "POST", "/prihlasit", 404},
	} {
		req := httptest.NewRequest(tc.method, "https://reditelstvi.polarita.cz"+tc.path, nil)
		req.Header.Set("X-Forwarded-User", tc.subject)
		req.Header.Set("X-Forwarded-Preferred-Username", "jednatel@example.test")
		rec := httptest.NewRecorder()
		p.ServeHTTP(rec, req)
		if rec.Code != tc.status {
			t.Fatalf("%s %s (%q): %d", tc.method, tc.path, tc.subject, rec.Code)
		}
		if tc.status == 200 && (!strings.Contains(rec.Body.String(), "jednatel@example.test") || !strings.Contains(rec.Body.String(), "STAT-1001") || strings.Contains(rec.Body.String(), "spravce@polarita.test")) {
			t.Fatal("Přehled neodpovídá osobnímu účtu")
		}
	}
}

func TestWebPreviewManifestAndLogout(t *testing.T) {
	// X08: Všech 18 stránek Astro + statické soubory musí vrátit HTTP 200 jak pod /web-test/, tak pod čistými odkazy /sluzby/, /akademie/ apod., a odhlášení musí relaci ukončit.
	tmpDir := t.TempDir()
	allManifestFiles := []string{
		"index.html",
		"sluzby/index.html",
		"projekce-a-revize/index.html",
		"rozvadece/index.html",
		"elektromobilita-dlm/index.html",
		"akademie/index.html",
		"akademie/poucena/index.html",
		"akademie/elektrotechnik-e2a/index.html",
		"akademie/vedouci-elektrotechnik/index.html",
		"akademie/trenazer-rt/index.html",
		"o-nas/index.html",
		"faq/index.html",
		"clanky/index.html",
		"clanky/wallboxy-svj-dlm/index.html",
		"clanky/revize-svj-odpovednost/index.html",
		"prevzeti-sanonu/index.html",
		"kalkulacka-svj/index.html",
		"obchod/index.html",
		"llms.txt",
		"llms-full.txt",
		"sitemap.xml",
		"robots.txt",
		"souhlas.js",
		"reklama-test.js",
		"obchod/nakup.js",
		"brand/polarita-logo.jpg",
		"brand/polarita-logo-stinovane.jpg",
		"brand/polarita-logo-bw.jpg",
		"brand/polarita-logo-bw-stinovane.jpg",
		"brand/polarita-logo-ohen.jpg",
	}
	for _, rel := range allManifestFiles {
		full := filepath.Join(tmpDir, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", rel, err)
		}
		if err := os.WriteFile(full, []byte("MARKER:"+rel), 0o644); err != nil {
			t.Fatalf("write %s: %v", rel, err)
		}
	}

	p := &portal{
		webRoot:  tmpDir,
		digest:   sha256.Sum256([]byte("synthetic")),
		sessions: make(map[string]time.Time),
	}

	reqWithCookie := func(method, path, body string, cookie *http.Cookie) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.RemoteAddr = "127.0.0.1:4010"
		if method == http.MethodPost {
			req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		}
		if cookie != nil {
			req.AddCookie(cookie)
		}
		rec := httptest.NewRecorder()
		p.ServeHTTP(rec, req)
		return rec
	}

	// 1. Nepřihlášený požadavek na náhled musí přesměrovat na přihlášení (303 -> /).
	for _, unauthPath := range []string{"/web-test/", "/web-test/sluzby/", "/sluzby/", "/akademie/", "/akademie/elektrotechnik-e2a/"} {
		rec := reqWithCookie(http.MethodGet, unauthPath, "", nil)
		if rec.Code != http.StatusSeeOther || rec.Header().Get("Location") != "/" {
			t.Fatalf("Unauthenticated %s expected 303 -> /, got %d (%q)", unauthPath, rec.Code, rec.Header().Get("Location"))
		}
	}

	// 2. Přihlášení testovacího správce.
	loginRec := reqWithCookie(http.MethodPost, "/prihlasit", "username=spravce&password=synthetic", nil)
	if loginRec.Code != http.StatusSeeOther {
		t.Fatalf("Login expected 303, got %d", loginRec.Code)
	}
	var sessionCookie *http.Cookie
	for _, c := range loginRec.Result().Cookies() {
		if c.Name == cookieName {
			sessionCookie = c
		}
	}
	if sessionCookie == nil || sessionCookie.Value == "" {
		t.Fatal("Missing session cookie after login")
	}

	// 3. Všech 18 stránek Astro (úvod + 17 podstránek, s lomítkem i bez lomítka, pod /web-test/ i z kořene).
	pageCases := []struct {
		path   string
		marker string
	}{
		{"/web-test/", "MARKER:index.html"},
		{"/web-test", "MARKER:index.html"},
	}
	subpages := []string{
		"sluzby",
		"projekce-a-revize",
		"rozvadece",
		"elektromobilita-dlm",
		"akademie",
		"akademie/poucena",
		"akademie/elektrotechnik-e2a",
		"akademie/vedouci-elektrotechnik",
		"akademie/trenazer-rt",
		"o-nas",
		"faq",
		"clanky",
		"clanky/wallboxy-svj-dlm",
		"clanky/revize-svj-odpovednost",
		"prevzeti-sanonu",
		"kalkulacka-svj",
		"obchod",
	}
	for _, slug := range subpages {
		marker := "MARKER:" + slug + "/index.html"
		pageCases = append(pageCases,
			struct{ path, marker string }{"/web-test/" + slug + "/", marker},
			struct{ path, marker string }{"/web-test/" + slug, marker},
			struct{ path, marker string }{"/" + slug + "/", marker},
			struct{ path, marker string }{"/" + slug, marker},
		)
	}
	for _, tc := range pageCases {
		rec := reqWithCookie(http.MethodGet, tc.path, "", sessionCookie)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET %s expected 200, got %d", tc.path, rec.Code)
		}
		if !strings.Contains(rec.Body.String(), tc.marker) {
			t.Fatalf("GET %s body %q does not contain %q", tc.path, rec.Body.String(), tc.marker)
		}
	}

	// 4. Statické soubory manifestu (GEO, JS, loga) musí rovněž vracet HTTP 200.
	for _, asset := range []string{
		"llms.txt", "llms-full.txt", "sitemap.xml", "robots.txt",
		"souhlas.js", "reklama-test.js", "obchod/nakup.js",
		"brand/polarita-logo.jpg", "brand/polarita-logo-stinovane.jpg",
		"brand/polarita-logo-bw.jpg", "brand/polarita-logo-bw-stinovane.jpg",
		"brand/polarita-logo-ohen.jpg",
	} {
		for _, prefix := range []string{"/web-test/", "/"} {
			rec := reqWithCookie(http.MethodGet, prefix+asset, "", sessionCookie)
			if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "MARKER:"+asset) {
				t.Fatalf("GET %s%s expected 200 with marker, got %d", prefix, asset, rec.Code)
			}
		}
	}

	// 5. Neznámá cesta a traversal musí vracet 404.
	for _, badPath := range []string{"/web-test/neexistuje/", "/web-test/..%2Fetc/passwd"} {
		rec := reqWithCookie(http.MethodGet, badPath, "", sessionCookie)
		if rec.Code != http.StatusNotFound {
			t.Fatalf("GET %s expected 404, got %d", badPath, rec.Code)
		}
	}

	// 6. Odhlášení musí ukončit relaci a znepřístupnit /prehled i všechny náhledové odkazy.
	logoutRec := reqWithCookie(http.MethodPost, "/odhlasit", "", sessionCookie)
	if logoutRec.Code != http.StatusSeeOther || logoutRec.Header().Get("Location") != "/" {
		t.Fatalf("Logout expected 303 -> /, got %d", logoutRec.Code)
	}
	for _, afterPath := range []string{"/prehled", "/web-test/", "/web-test/sluzby/", "/sluzby/", "/akademie/", "/akademie/elektrotechnik-e2a/"} {
		rec := reqWithCookie(http.MethodGet, afterPath, "", sessionCookie)
		if rec.Code != http.StatusSeeOther || rec.Header().Get("Location") != "/" {
			t.Fatalf("Post-logout %s expected 303 -> /, got %d", afterPath, rec.Code)
		}
	}
}

func TestShowMonitorRedTeam(t *testing.T) {
	origMonitor := monitorFile
	t.Cleanup(func() { monitorFile = origMonitor })
	tmpDir := t.TempDir()
	now := time.Now().UTC().Unix()

	cases := []struct {
		name           string
		payload        string
		wantCode       int
		wantSubstr     string
		forbidSubstr   string
	}{
		{
			name:         "fresh_valid",
			payload:      fmt.Sprintf(`{"_meta":{"zapsano":%d,"livestatus_ok":true},"Check_MK":{"stav":0,"cas":%d},"Polarita Paperclip":{"stav":0,"cas":%d}}`, now-5, now-5, now-5),
			wantCode:     http.StatusOK,
			wantSubstr:   "V provozu",
			forbidSubstr: "Čeká na aktuální měření",
		},
		{
			name:         "stale_181s",
			payload:      fmt.Sprintf(`{"_meta":{"zapsano":%d,"livestatus_ok":true},"Check_MK":{"stav":0,"cas":%d},"Polarita Paperclip":{"stav":0,"cas":%d}}`, now-5, now-5, now-181),
			wantCode:     http.StatusOK,
			wantSubstr:   "Čeká na aktuální měření",
			forbidSubstr: "V provozu",
		},
		{
			name:         "livestatus_false",
			payload:      fmt.Sprintf(`{"_meta":{"zapsano":%d,"livestatus_ok":false},"Check_MK":{"stav":0,"cas":%d},"Polarita Paperclip":{"stav":0,"cas":%d}}`, now-5, now-5, now-5),
			wantCode:     http.StatusOK,
			wantSubstr:   "Čeká na aktuální měření",
			forbidSubstr: "V provozu",
		},
		{
			name:         "missing_meta",
			payload:      fmt.Sprintf(`{"Check_MK":{"stav":0,"cas":%d},"Polarita Paperclip":{"stav":0,"cas":%d}}`, now-5, now-5),
			wantCode:     http.StatusOK,
			wantSubstr:   "Čeká na aktuální měření",
			forbidSubstr: "V provozu",
		},
		{
			name:         "checkmk_failed",
			payload:      fmt.Sprintf(`{"_meta":{"zapsano":%d,"livestatus_ok":true},"Check_MK":{"stav":2,"cas":%d},"Polarita Paperclip":{"stav":0,"cas":%d}}`, now-5, now-5, now-5),
			wantCode:     http.StatusOK,
			wantSubstr:   "Čeká na aktuální měření",
			forbidSubstr: "V provozu",
		},
		{
			name:         "missing_stav_field",
			payload:      fmt.Sprintf(`{"_meta":{"zapsano":%d,"livestatus_ok":true},"Check_MK":{"stav":0,"cas":%d},"Polarita Paperclip":{"cas":%d}}`, now-5, now-5, now-5),
			wantCode:     http.StatusOK,
			wantSubstr:   "Čeká na aktuální měření",
			forbidSubstr: "V provozu",
		},
		{
			name:     "empty_json",
			payload:  `{}`,
			wantCode: http.StatusServiceUnavailable,
		},
		{
			name:     "only_meta_and_core",
			payload:  fmt.Sprintf(`{"_meta":{"zapsano":%d,"livestatus_ok":true},"Check_MK":{"stav":0,"cas":%d}}`, now-5, now-5),
			wantCode: http.StatusServiceUnavailable,
		},
		{
			name:     "bad_json",
			payload:  `{not-json`,
			wantCode: http.StatusServiceUnavailable,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(tmpDir, tc.name+".json")
			if err := os.WriteFile(path, []byte(tc.payload), 0o600); err != nil {
				t.Fatal(err)
			}
			monitorFile = path
			rec := httptest.NewRecorder()
			showMonitor(rec)
			if rec.Code != tc.wantCode {
				t.Fatalf("%s: expected HTTP %d, got %d (%s)", tc.name, tc.wantCode, rec.Code, rec.Body.String())
			}
			body := rec.Body.String()
			if tc.wantSubstr != "" && !strings.Contains(body, tc.wantSubstr) {
				t.Fatalf("%s: expected substring %q in %s", tc.name, tc.wantSubstr, body)
			}
			if tc.forbidSubstr != "" && strings.Contains(body, tc.forbidSubstr) {
				t.Fatalf("%s: forbidden substring %q in %s", tc.name, tc.forbidSubstr, body)
			}
		})
	}
}
