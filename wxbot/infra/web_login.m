// Standalone macOS WKWebView login window shared across content sources (e.g. 知乎, 微博).
//
// Opens an isolated, non-persistent WebKit window to `--url` so the user can scan the site's
// official QR code (and complete any safety verification) without touching Safari/Chrome cookies.
// Once every cookie in `--require` appears under `--domain` in WKHTTPCookieStore, emits one JSON
// line on stdout with the allowlisted `--cookies` values and exits cleanly.
//
// Build (also compiled on demand by wxbot/infra/weblogin.py into data/bin/web-login):
//   clang -O2 -fobjc-arc -Wall -Wextra -framework Cocoa -framework WebKit -o web-login wxbot/infra/web_login.m

#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const NSTimeInterval kDefaultTimeout = 300.0;
static const NSTimeInterval kPollInterval = 0.5;
static const NSTimeInterval kCaptureDebounce = 0.35;

static NSString *normDomain(NSString *domain) {
    return [[(domain ?: @"") lowercaseString]
        stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"."]];
}

static NSArray<NSString *> *splitCSV(NSString *csv) {
    NSMutableArray<NSString *> *out = [NSMutableArray array];
    NSCharacterSet *ws = [NSCharacterSet whitespaceAndNewlineCharacterSet];
    for (NSString *part in [(csv ?: @"") componentsSeparatedByString:@","]) {
        NSString *s = [part stringByTrimmingCharactersInSet:ws];
        if (s.length > 0) [out addObject:s];
    }
    return out;
}

static NSString *cleanCookieValue(NSString *raw) {
    if (!raw) return @"";
    NSString *v = [raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if ([v rangeOfString:@"\r"].location != NSNotFound || [v rangeOfString:@"\n"].location != NSNotFound) {
        return @"";
    }
    NSString *unq = [v stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"\"'"]];
    return (unq.length == 0 || [[unq lowercaseString] isEqualToString:@"deleted"]) ? @"" : v;
}

static NSString *htmlEscape(NSString *s) {
    NSMutableString *m = [(s ?: @"") mutableCopy];
    [m replaceOccurrencesOfString:@"&" withString:@"&amp;" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"<" withString:@"&lt;" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@">" withString:@"&gt;" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\"" withString:@"&quot;" options:0 range:NSMakeRange(0, m.length)];
    return m;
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

@interface WebLoginDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKHTTPCookieStoreObserver>
@property (nonatomic, copy) NSString *signinURL;
@property (nonatomic, copy) NSString *windowTitle;
@property (nonatomic, copy) NSString *cookieDomain;
@property (nonatomic, copy) NSString *cookieSubdomainSuffix;
@property (nonatomic, strong) NSSet<NSString *> *cookieNames;
@property (nonatomic, strong) NSArray<NSString *> *requiredNames;
@property (nonatomic, assign) NSTimeInterval timeoutSeconds;
@property (nonatomic, assign) BOOL watchStdin;
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSMutableArray *eventSources;
@property (nonatomic, assign) BOOL captureScheduled;
@property (nonatomic, assign) BOOL finished;
@end

@implementation WebLoginDelegate

- (instancetype)initWithURL:(NSString *)url title:(NSString *)title domain:(NSString *)domain
                    cookies:(NSSet<NSString *> *)cookies required:(NSArray<NSString *> *)required
                    timeout:(NSTimeInterval)timeout watchStdin:(BOOL)watchStdin {
    if ((self = [super init])) {
        _signinURL = [url copy];
        _windowTitle = [title copy];
        _cookieDomain = normDomain(domain);
        _cookieSubdomainSuffix = [@"." stringByAppendingString:_cookieDomain];
        _cookieNames = cookies;
        _requiredNames = required;
        _timeoutSeconds = timeout;
        _watchStdin = watchStdin;
        _eventSources = [NSMutableArray array];
    }
    return self;
}

- (void)setupMenuBar {
    NSMenu *mainMenu = [[NSMenu alloc] init];
    NSMenuItem *appItem = [[NSMenuItem alloc] init];
    NSMenu *appMenu = [[NSMenu alloc] init];
    [appMenu addItemWithTitle:@"关闭登录窗口" action:@selector(cancelLogin:) keyEquivalent:@"q"];
    [appItem setSubmenu:appMenu];
    [mainMenu addItem:appItem];

    NSMenuItem *editItem = [[NSMenuItem alloc] init];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"编辑"];
    [editMenu addItemWithTitle:@"撤销" action:@selector(undo:) keyEquivalent:@"z"];
    [editMenu addItemWithTitle:@"剪切" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"拷贝" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"粘贴" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"全选" action:@selector(selectAll:) keyEquivalent:@"a"];
    [editItem setSubmenu:editMenu];
    [mainMenu addItem:editItem];

    NSMenuItem *winItem = [[NSMenuItem alloc] init];
    NSMenu *winMenu = [[NSMenu alloc] initWithTitle:@"窗口"];
    [winMenu addItemWithTitle:@"关闭窗口" action:@selector(performClose:) keyEquivalent:@"w"];
    [winItem setSubmenu:winMenu];
    [mainMenu addItem:winItem];

    [NSApp setMainMenu:mainMenu];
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

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    [self setupMenuBar];
    [self setupSignalsAndStdin];

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    cfg.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];
    cfg.applicationNameForUserAgent = @"Version/18.0 Safari/605.1.15";
    WKWebpagePreferences *prefs = [[WKWebpagePreferences alloc] init];
    prefs.allowsContentJavaScript = YES;
    cfg.defaultWebpagePreferences = prefs;

    NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
                            | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
    self.window = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, 920, 680)
                                              styleMask:style backing:NSBackingStoreBuffered defer:NO];
    self.window.title = self.windowTitle;
    self.window.minSize = NSMakeSize(520, 560);
    self.window.releasedWhenClosed = NO;
    self.window.delegate = self;
    [self.window center];

    self.webView = [[WKWebView alloc] initWithFrame:self.window.contentView.bounds configuration:cfg];
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.webView.navigationDelegate = self;
    self.webView.UIDelegate = self;
    [self.window.contentView addSubview:self.webView];

    [cfg.websiteDataStore.httpCookieStore addObserver:self];

    __weak typeof(self) weakSelf = self;
    [NSTimer scheduledTimerWithTimeInterval:kPollInterval repeats:YES block:^(NSTimer *t) {
        (void)t;
        [weakSelf inspectCookiesFinalize:NO];
    }];
    [NSTimer scheduledTimerWithTimeInterval:self.timeoutSeconds repeats:NO block:^(NSTimer *t) {
        (void)t;
        [weakSelf finishWithPayload:@{@"status": @"expired"}];
    }];

    [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:self.signinURL]]];

    [self.window makeKeyAndOrderFront:nil];
    [self.window orderFrontRegardless];
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    [NSApp activateIgnoringOtherApps:YES];
#pragma clang diagnostic pop
    if (@available(macOS 14.0, *)) {
        [NSApp activate];
    }
}

- (void)cancelLogin:(id)sender { (void)sender; [self finishWithPayload:@{@"status": @"canceled"}]; }
- (void)windowWillClose:(NSNotification *)n { (void)n; [self finishWithPayload:@{@"status": @"canceled"}]; }
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender { (void)sender; return NO; }

- (void)cookiesDidChangeInCookieStore:(WKHTTPCookieStore *)store {
    (void)store;
    [self inspectCookiesFinalize:NO];
}

- (void)webView:(WKWebView *)webView decidePolicyForNavigationAction:(WKNavigationAction *)action
decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    (void)webView;
    NSString *scheme = [action.request.URL.scheme lowercaseString];
    BOOL allowed = [scheme isEqualToString:@"https"] || [scheme isEqualToString:@"http"]
                || [scheme isEqualToString:@"about"] || [scheme isEqualToString:@"data"]
                || [scheme isEqualToString:@"blob"];
    decisionHandler(allowed ? WKNavigationActionPolicyAllow : WKNavigationActionPolicyCancel);
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)nav {
    (void)webView; (void)nav;
    [self inspectCookiesFinalize:NO];
}

- (void)showLoadError:(NSError *)error {
    if (self.finished) return;
    if ([error.domain isEqualToString:NSURLErrorDomain] && error.code == NSURLErrorCancelled) return;
    if ([error.domain isEqualToString:@"WebKitErrorDomain"] && error.code == 102) return;
    NSString *html = [NSString stringWithFormat:
        @"<!doctype html><meta charset=utf-8><style>"
        @"body{font-family:-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;"
        @"min-height:100vh;margin:0;background:#f5f5f7;color:#1d1d1f;text-align:center}"
        @".box{max-width:420px;padding:28px;background:#fff;border-radius:14px;box-shadow:0 4px 20px rgba(0,0,0,.08)}"
        @"h2{margin:0 0 10px;font-size:18px}p{margin:0 0 18px;color:#6e6e73;font-size:13px;line-height:1.5}"
        @".btn{display:inline-block;background:#007aff;color:#fff;text-decoration:none;border-radius:8px;padding:8px 18px;font-size:14px}"
        @"</style><div class=box><h2>无法打开%@</h2><p>%@</p><a class=btn href=\"%@\">重试</a></div>",
        htmlEscape(self.windowTitle),
        htmlEscape(error.localizedDescription ?: @"网络连接失败"),
        htmlEscape(self.signinURL)];
    [self.webView loadHTMLString:html baseURL:nil];
}

- (void)webView:(WKWebView *)webView didFailProvisionalNavigation:(WKNavigation *)nav withError:(NSError *)error {
    (void)webView; (void)nav;
    [self showLoadError:error];
}

- (void)webView:(WKWebView *)webView didFailNavigation:(WKNavigation *)nav withError:(NSError *)error {
    (void)webView; (void)nav;
    [self showLoadError:error];
}

- (WKWebView *)webView:(WKWebView *)webView createWebViewWithConfiguration:(WKWebViewConfiguration *)cfg
   forNavigationAction:(WKNavigationAction *)action windowFeatures:(WKWindowFeatures *)wf {
    (void)cfg; (void)wf;
    if (!action.targetFrame.isMainFrame && action.request.URL) {
        NSString *scheme = [action.request.URL.scheme lowercaseString];
        if ([scheme isEqualToString:@"https"] || [scheme isEqualToString:@"http"]) {
            [webView loadRequest:action.request];
        }
    }
    return nil;
}

- (void)inspectCookiesFinalize:(BOOL)finalizeNow {
    if (self.finished) return;
    __weak typeof(self) weakSelf = self;
    [self.webView.configuration.websiteDataStore.httpCookieStore getAllCookies:^(NSArray<NSHTTPCookie *> *cookies) {
        __strong typeof(weakSelf) self = weakSelf;
        if (!self || self.finished) return;

        NSMutableDictionary<NSString *, NSString *> *found = [NSMutableDictionary dictionary];
        NSMutableSet<NSString *> *fromRoot = [NSMutableSet set];
        NSDate *now = [NSDate date];

        for (NSHTTPCookie *c in cookies) {
            if (![self.cookieNames containsObject:c.name]) continue;
            NSString *d = normDomain(c.domain);
            BOOL root = [d isEqualToString:self.cookieDomain];
            if (!root && ![d hasSuffix:self.cookieSubdomainSuffix]) continue;
            if (c.expiresDate && [c.expiresDate compare:now] != NSOrderedDescending) continue;
            NSString *val = cleanCookieValue(c.value);
            if (val.length == 0) continue;

            if (found[c.name] == nil || (root && ![fromRoot containsObject:c.name])) {
                found[c.name] = val;
                if (root) [fromRoot addObject:c.name];
            }
        }

        for (NSString *req in self.requiredNames) {
            if (found[req].length == 0) {
                if (finalizeNow) self.captureScheduled = NO;
                return;
            }
        }

        if (!finalizeNow) {
            if (!self.captureScheduled) {
                self.captureScheduled = YES;
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(kCaptureDebounce * NSEC_PER_SEC)),
                               dispatch_get_main_queue(), ^{
                    [self inspectCookiesFinalize:YES];
                });
            }
            return;
        }

        [self finishWithPayload:@{@"status": @"ok", @"cookies": found}];
    }];
}

- (void)finishWithPayload:(NSDictionary *)payload {
    if (self.finished) return;
    self.finished = YES;
    [self.window orderOut:nil];
    emitJSON(payload);
    exit(0);
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *urlStr = nil, *title = @"扫码登录", *domain = nil, *cookiesCSV = nil, *requireCSV = nil;
        NSTimeInterval timeout = kDefaultTimeout;
        BOOL watchStdin = NO;

        for (int i = 1; i < argc; i++) {
            if      (!strcmp(argv[i], "--url")     && i + 1 < argc) urlStr = @(argv[++i]);
            else if (!strcmp(argv[i], "--title")   && i + 1 < argc) title = @(argv[++i]);
            else if (!strcmp(argv[i], "--domain")  && i + 1 < argc) domain = @(argv[++i]);
            else if (!strcmp(argv[i], "--cookies") && i + 1 < argc) cookiesCSV = @(argv[++i]);
            else if (!strcmp(argv[i], "--require") && i + 1 < argc) requireCSV = @(argv[++i]);
            else if (!strcmp(argv[i], "--timeout") && i + 1 < argc) {
                double t = atof(argv[++i]);
                if (t >= 10.0 && t <= 1800.0) timeout = t;
            } else if (!strcmp(argv[i], "--watch-stdin")) {
                watchStdin = YES;
            }
        }

        NSURL *parsedURL = urlStr ? [NSURL URLWithString:urlStr] : nil;
        NSString *scheme = [parsedURL.scheme lowercaseString];
        NSArray<NSString *> *cookieList = splitCSV(cookiesCSV);
        NSArray<NSString *> *reqList = splitCSV(requireCSV);
        if (!parsedURL || (![scheme isEqualToString:@"https"] && ![scheme isEqualToString:@"http"])
            || normDomain(domain).length == 0 || cookieList.count == 0 || reqList.count == 0) {
            emitJSON(@{@"status": @"error", @"detail": @"invalid arguments"});
            return 2;
        }

        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        WebLoginDelegate *delegate = [[WebLoginDelegate alloc]
            initWithURL:urlStr title:title domain:domain cookies:[NSSet setWithArray:cookieList]
               required:reqList timeout:timeout watchStdin:watchStdin];
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
