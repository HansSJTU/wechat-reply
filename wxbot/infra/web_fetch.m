// Standalone headless macOS WKWebView helper (`wxbot/infra/web_fetch.m` -> `data/bin/web-fetch`).
//
// Loads an allowlisted HTTPS page in an isolated, non-persistent, offscreen WKWebView (no Dock icon,
// no window, no focus steal, no media autoplay) and captures the matching JSON API response
// (`--api-match`) issued by the page's own frontend scripts, emitting one JSON line on stdout.
// An HTTP 2xx response whose body contains `--body-match` (when given) ends the load at once; any other
// one is held for a few seconds in case the page retries, and emitted if nothing better follows.
// With `--render-data` instead of `--api-match`: the page's <script id="RENDER_DATA">, once it is there.
// Optional session cookies can be passed via the `WEBFETCH_COOKIES` environment variable (scoped to
// `--cookie-domain`) so credentials never appear in process argv.
//
// Build (compiled on demand by wxbot/infra/webfetch.py into data/bin/web-fetch):
//   clang -O2 -fobjc-arc -Wall -Wextra -framework Cocoa -framework WebKit -o web-fetch wxbot/infra/web_fetch.m

#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const NSTimeInterval kDefaultTimeout = 15.0;
static const NSTimeInterval kPageDataPoll = 0.3;
static const NSTimeInterval kRetryGrace = 3.0;  // how long a poor response waits for a better one

static NSString *normDomain(NSString *domain) {
    return [[(domain ?: @"") lowercaseString]
        stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"."]];
}

static NSArray<NSString *> *splitDomains(NSString *csv) {
    NSMutableArray<NSString *> *out = [NSMutableArray array];
    NSCharacterSet *ws = [NSCharacterSet whitespaceAndNewlineCharacterSet];
    for (NSString *part in [(csv ?: @"") componentsSeparatedByString:@","]) {
        NSString *d = normDomain([part stringByTrimmingCharactersInSet:ws]);
        if (d.length > 0) [out addObject:d];
    }
    return out;
}

static BOOL hostInDomains(NSString *host, NSArray<NSString *> *domains) {
    NSString *h = normDomain(host);
    if (h.length == 0) return NO;
    for (NSString *d in domains) {
        if ([h isEqualToString:d]) return YES;
        NSString *suffix = [@"." stringByAppendingString:d];
        if ([h hasSuffix:suffix]) return YES;
    }
    return NO;
}

static NSArray<NSHTTPCookie *> *parseEnvCookies(NSString *raw, NSString *domain) {
    NSString *d = normDomain(domain);
    if (raw.length == 0 || d.length == 0) return @[];
    NSString *dotDomain = [@"." stringByAppendingString:d];
    NSCharacterSet *ws = [NSCharacterSet whitespaceAndNewlineCharacterSet];
    NSMutableArray<NSHTTPCookie *> *out = [NSMutableArray array];
    for (NSString *part in [raw componentsSeparatedByString:@";"]) {
        NSString *s = [part stringByTrimmingCharactersInSet:ws];
        NSRange eq = [s rangeOfString:@"="];
        if (eq.location == NSNotFound || eq.location == 0) continue;
        NSString *name = [[s substringToIndex:eq.location] stringByTrimmingCharactersInSet:ws];
        NSString *val = [[s substringFromIndex:eq.location + 1] stringByTrimmingCharactersInSet:ws];
        if (name.length == 0 || val.length == 0) continue;
        if ([name rangeOfString:@"\r"].location != NSNotFound || [name rangeOfString:@"\n"].location != NSNotFound) continue;
        if ([val rangeOfString:@"\r"].location != NSNotFound || [val rangeOfString:@"\n"].location != NSNotFound) continue;
        NSHTTPCookie *cookie = [NSHTTPCookie cookieWithProperties:@{
            NSHTTPCookieName: name,
            NSHTTPCookieValue: val,
            NSHTTPCookieDomain: dotDomain,
            NSHTTPCookiePath: @"/",
            NSHTTPCookieSecure: @"TRUE",
        }];
        if (cookie) [out addObject:cookie];
    }
    return out;
}

static NSString *jsonStringLiteral(NSString *s) {
    NSData *d = [NSJSONSerialization dataWithJSONObject:@[s ?: @""] options:0 error:nil];
    if (!d) return @"\"\"";
    NSString *arr = [[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding];
    if (arr.length < 2) return @"\"\"";
    return [arr substringWithRange:NSMakeRange(1, arr.length - 2)];
}

static void emitJSON(NSDictionary *payload) {
    NSError *err = nil;
    NSData *json = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&err];
    if (json && !err) {
        fwrite(json.bytes, 1, json.length, stdout);
        fputc('\n', stdout);
    } else {
        fputs("{\"status\":\"error\",\"detail\":\"serialize failed\"}\n", stdout);
    }
    fflush(stdout);
}

@interface WebFetchDelegate : NSObject <NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler>
@property (nonatomic, copy) NSString *targetURL;
@property (nonatomic, copy) NSString *apiMatch;
@property (nonatomic, copy) NSString *bodyMatch;
@property (nonatomic, copy) NSString *cookieDomain;
@property (nonatomic, copy) NSString *rawCookies;
@property (nonatomic, strong) NSArray<NSString *> *allowHosts;
@property (nonatomic, assign) NSTimeInterval timeoutSeconds;
@property (nonatomic, assign) BOOL watchStdin;
@property (nonatomic, assign) BOOL wantRenderData;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSMutableArray *eventSources;
@property (nonatomic, strong) NSDictionary *pending;  // the latest poor response
@property (nonatomic, assign) BOOL finished;
@end

@implementation WebFetchDelegate

- (instancetype)initWithURL:(NSString *)url allowHosts:(NSArray<NSString *> *)hosts
                   apiMatch:(NSString *)apiMatch cookieDomain:(NSString *)cookieDomain
                 rawCookies:(NSString *)rawCookies timeout:(NSTimeInterval)timeout watchStdin:(BOOL)watchStdin {
    if ((self = [super init])) {
        _targetURL = [url copy];
        _allowHosts = [hosts copy];
        _apiMatch = [apiMatch copy];
        _cookieDomain = [cookieDomain copy];
        _rawCookies = [rawCookies copy];
        _timeoutSeconds = timeout;
        _watchStdin = watchStdin;
        _eventSources = [NSMutableArray array];
    }
    return self;
}

- (void)setupSignalsAndStdin {
    __weak typeof(self) weakSelf = self;
    int sigs[] = {SIGTERM, SIGINT};
    for (size_t i = 0; i < sizeof(sigs) / sizeof(sigs[0]); i++) {
        signal(sigs[i], SIG_IGN);
        dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)sigs[i], 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(src, ^{
            [weakSelf finishWithPayload:@{@"status": @"canceled"}];
        });
        dispatch_resume(src);
        [self.eventSources addObject:src];
    }
    if (self.watchStdin) {
        dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, STDIN_FILENO, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(src, ^{
            char buf[64];
            if (read(STDIN_FILENO, buf, sizeof(buf)) <= 0) {
                [weakSelf finishWithPayload:@{@"status": @"canceled"}];
            }
        });
        dispatch_resume(src);
        [self.eventSources addObject:src];
    }
}

- (NSString *)hookScript {
    return [NSString stringWithFormat:
        @"(function(){"
        @"  const NEEDLE = %@;"
        @"  function report(u, st, txt) {"
        @"    if (!txt) return;"
        @"    const s = String(txt).trimStart();"
        @"    if (!s.startsWith('{')) return;"
        @"    try { window.webkit.messageHandlers.captured.postMessage({url: String(u || ''), http_status: Number(st || 0), body: String(txt)}); } catch(e) {}"
        @"  }"
        @"  const origFetch = window.fetch;"
        @"  if (origFetch) {"
        @"    window.fetch = async function(...args) {"
        @"      const u = (args[0] && args[0].url) ? args[0].url : String(args[0] || '');"
        @"      const res = await origFetch.apply(this, args);"
        @"      if (u.includes(NEEDLE)) {"
        @"        try { res.clone().text().then(t => report(u, res.status, t)).catch(()=>{}); } catch(e) {}"
        @"      }"
        @"      return res;"
        @"    };"
        @"  }"
        @"  const origOpen = XMLHttpRequest.prototype.open;"
        @"  const origSend = XMLHttpRequest.prototype.send;"
        @"  XMLHttpRequest.prototype.open = function(m, u, ...rest) {"
        @"    this.__wf_u = String(u || '');"
        @"    return origOpen.call(this, m, u, ...rest);"
        @"  };"
        @"  XMLHttpRequest.prototype.send = function(...args) {"
        @"    this.addEventListener('load', function() {"
        @"      const u = this.__wf_u || '';"
        @"      if (u.includes(NEEDLE)) {"
        @"        try { report(u, this.status, this.responseText || ''); } catch(e) {}"
        @"      }"
        @"    });"
        @"    return origSend.apply(this, args);"
        @"  };"
        @"})();",
        jsonStringLiteral(self.apiMatch)];
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    [self setupSignalsAndStdin];

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    cfg.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];
    cfg.applicationNameForUserAgent = @"Version/18.0 Safari/605.1.15";
    cfg.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeAll;
    WKWebpagePreferences *prefs = [[WKWebpagePreferences alloc] init];
    prefs.allowsContentJavaScript = YES;
    cfg.defaultWebpagePreferences = prefs;

    WKUserContentController *ucc = [[WKUserContentController alloc] init];
    [ucc addScriptMessageHandler:self name:@"captured"];
    if (self.apiMatch.length > 0) {
        [ucc addUserScript:[[WKUserScript alloc] initWithSource:[self hookScript]
                                                  injectionTime:WKUserScriptInjectionTimeAtDocumentStart
                                               forMainFrameOnly:YES]];
    }
    cfg.userContentController = ucc;

    self.webView = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, 1280, 800) configuration:cfg];
    self.webView.navigationDelegate = self;
    self.webView.UIDelegate = self;

    __weak typeof(self) weakSelf = self;
    [NSTimer scheduledTimerWithTimeInterval:self.timeoutSeconds repeats:NO block:^(NSTimer *t) {
        (void)t;
        [weakSelf handleTimeout];
    }];
    if (self.wantRenderData) {
        [NSTimer scheduledTimerWithTimeInterval:kPageDataPoll repeats:YES block:^(NSTimer *t) {
            (void)t;
            [weakSelf inspectRenderData];
        }];
    }

    NSArray<NSHTTPCookie *> *cookies = parseEnvCookies(self.rawCookies, self.cookieDomain);
    if (cookies.count == 0) {
        [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:self.targetURL]]];
        return;
    }
    dispatch_group_t grp = dispatch_group_create();
    WKHTTPCookieStore *store = cfg.websiteDataStore.httpCookieStore;
    for (NSHTTPCookie *c in cookies) {
        dispatch_group_enter(grp);
        [store setCookie:c completionHandler:^{
            dispatch_group_leave(grp);
        }];
    }
    dispatch_group_notify(grp, dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) self = weakSelf;
        if (self && !self.finished) {
            [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:self.targetURL]]];
        }
    });
}

- (void)inspectRenderData {
    if (self.finished || !hostInDomains(self.webView.URL.host, self.allowHosts)) return;
    // not while the document is still arriving: its last script could be half there
    NSString *js = @"(function(){const e = document.getElementById('RENDER_DATA');"
                   @"return (e && document.readyState !== 'loading' && e.textContent) || '';})()";
    __weak typeof(self) weakSelf = self;
    [self.webView evaluateJavaScript:js completionHandler:^(id res, NSError *err) {
        (void)err;
        __strong typeof(weakSelf) self = weakSelf;
        if (!self || ![res isKindOfClass:[NSString class]] || [(NSString *)res length] == 0) return;
        [self finishWithPayload:@{
            @"status": @"ok",
            @"href": self.webView.URL.absoluteString ?: @"",
            @"render_data": res,
        }];
    }];
}

- (void)handleTimeout {
    if (self.finished) return;
    if (self.pending) {
        [self finishWithPayload:self.pending];
        return;
    }
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1.0 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [weakSelf finishWithPayload:@{@"status": @"timeout"}];
    });
    NSString *diagJS =
        @"JSON.stringify({"
        @"  href: String(location.href || ''),"
        @"  render_data: (document.getElementById('RENDER_DATA') && document.getElementById('RENDER_DATA').textContent) || '',"
        @"  text: ((document.body && document.body.innerText) || '').slice(0, 300)"
        @"})";
    [self.webView evaluateJavaScript:diagJS completionHandler:^(id res, NSError *err) {
        (void)err;
        NSDictionary *extra = nil;
        if ([res isKindOfClass:[NSString class]]) {
            NSData *d = [(NSString *)res dataUsingEncoding:NSUTF8StringEncoding];
            id parsed = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
            if ([parsed isKindOfClass:[NSDictionary class]]) extra = parsed;
        }
        NSMutableDictionary *payload = [NSMutableDictionary dictionaryWithObject:@"timeout" forKey:@"status"];
        if (extra) [payload addEntriesFromDictionary:extra];
        [weakSelf finishWithPayload:payload];
    }];
}

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    (void)userContentController;
    if (self.finished || !message.frameInfo.isMainFrame) return;
    if (!hostInDomains(message.frameInfo.securityOrigin.host, self.allowHosts)) return;
    if (![message.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *d = message.body;
    NSString *body = [d[@"body"] isKindOfClass:[NSString class]] ? d[@"body"] : @"";
    if (body.length == 0) return;
    NSString *url = [d[@"url"] isKindOfClass:[NSString class]] ? d[@"url"] : @"";
    NSNumber *st = [d[@"http_status"] isKindOfClass:[NSNumber class]] ? d[@"http_status"] : @0;
    NSDictionary *payload = @{@"status": @"ok", @"url": url, @"http_status": st, @"body": body};
    NSInteger code = st.integerValue;
    if (code >= 200 && code < 300 && (self.bodyMatch.length == 0 || [body containsString:self.bodyMatch])) {
        [self finishWithPayload:payload];
        return;
    }
    BOOL first = self.pending == nil;
    self.pending = payload;
    if (!first) return;
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(kRetryGrace * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) self = weakSelf;
        if (self) [self finishWithPayload:self.pending];
    });
}

- (void)webView:(WKWebView *)webView decidePolicyForNavigationAction:(WKNavigationAction *)action
decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    (void)webView;
    NSURL *u = action.request.URL;
    NSString *scheme = [u.scheme lowercaseString];
    if ([scheme isEqualToString:@"about"] || [scheme isEqualToString:@"blob"] || [scheme isEqualToString:@"data"]) {
        decisionHandler(WKNavigationActionPolicyAllow);
        return;
    }
    if (![scheme isEqualToString:@"https"]) {
        decisionHandler(WKNavigationActionPolicyCancel);
        return;
    }
    BOOL isMain = (action.targetFrame == nil) || action.targetFrame.isMainFrame;
    if (isMain && !hostInDomains(u.host, self.allowHosts)) {
        decisionHandler(WKNavigationActionPolicyCancel);
        return;
    }
    decisionHandler(WKNavigationActionPolicyAllow);
}

- (WKWebView *)webView:(WKWebView *)webView createWebViewWithConfiguration:(WKWebViewConfiguration *)cfg
   forNavigationAction:(WKNavigationAction *)action windowFeatures:(WKWindowFeatures *)wf {
    (void)webView; (void)cfg; (void)action; (void)wf;
    return nil;
}

- (void)handleNavError:(NSError *)error {
    if (self.finished || self.pending) return;  // a held response is on its way out
    if ([error.domain isEqualToString:NSURLErrorDomain] && error.code == NSURLErrorCancelled) return;
    if ([error.domain isEqualToString:@"WebKitErrorDomain"] && error.code == 102) return;
    [self finishWithPayload:@{
        @"status": @"error",
        @"detail": error.localizedDescription ?: @"navigation failed",
    }];
}

- (void)webView:(WKWebView *)webView didFailProvisionalNavigation:(WKNavigation *)nav withError:(NSError *)error {
    (void)webView; (void)nav;
    [self handleNavError:error];
}

- (void)webView:(WKWebView *)webView didFailNavigation:(WKNavigation *)nav withError:(NSError *)error {
    (void)webView; (void)nav;
    [self handleNavError:error];
}

- (void)finishWithPayload:(NSDictionary *)payload {
    if (self.finished) return;
    self.finished = YES;
    [self.webView stopLoading];
    emitJSON(payload);
    exit(0);
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *urlStr = nil, *hostsCSV = nil, *apiMatch = nil, *bodyMatch = nil, *cookieDomain = nil;
        NSTimeInterval timeout = kDefaultTimeout;
        BOOL watchStdin = NO, wantRenderData = NO;

        for (int i = 1; i < argc; i++) {
            if      (!strcmp(argv[i], "--url")           && i + 1 < argc) urlStr = @(argv[++i]);
            else if (!strcmp(argv[i], "--allow-hosts")   && i + 1 < argc) hostsCSV = @(argv[++i]);
            else if (!strcmp(argv[i], "--api-match")     && i + 1 < argc) apiMatch = @(argv[++i]);
            else if (!strcmp(argv[i], "--body-match")    && i + 1 < argc) bodyMatch = @(argv[++i]);
            else if (!strcmp(argv[i], "--cookie-domain") && i + 1 < argc) cookieDomain = @(argv[++i]);
            else if (!strcmp(argv[i], "--timeout")       && i + 1 < argc) {
                double t = atof(argv[++i]);
                if (t >= 2.0 && t <= 120.0) timeout = t;
            } else if (!strcmp(argv[i], "--watch-stdin")) {
                watchStdin = YES;
            } else if (!strcmp(argv[i], "--render-data")) {
                wantRenderData = YES;
            }
        }

        NSURL *parsedURL = urlStr ? [NSURL URLWithString:urlStr] : nil;
        NSString *scheme = [parsedURL.scheme lowercaseString];
        NSArray<NSString *> *hosts = splitDomains(hostsCSV);
        if (!parsedURL || ![scheme isEqualToString:@"https"] || hosts.count == 0
            || !hostInDomains(parsedURL.host, hosts) || ((apiMatch ?: @"").length == 0 && !wantRenderData)) {
            emitJSON(@{@"status": @"error", @"detail": @"invalid arguments"});
            return 2;
        }
        if (cookieDomain && !hostInDomains(cookieDomain, hosts)) {
            emitJSON(@{@"status": @"error", @"detail": @"cookie domain outside allow-hosts"});
            return 2;
        }

        const char *envCookies = getenv("WEBFETCH_COOKIES");
        NSString *rawCookies = envCookies ? @(envCookies) : @"";
        unsetenv("WEBFETCH_COOKIES");

        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyProhibited];
        WebFetchDelegate *delegate = [[WebFetchDelegate alloc]
            initWithURL:urlStr allowHosts:hosts apiMatch:apiMatch
           cookieDomain:cookieDomain ?: @"" rawCookies:rawCookies
                timeout:timeout watchStdin:watchStdin];
        delegate.bodyMatch = bodyMatch;
        delegate.wantRenderData = wantRenderData;
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
