// Standalone headless macOS WKWebView HTML -> single long PNG renderer
// (`wxbot/infra/web_render.m` -> `data/bin/web-render`).
//
// Renders a self-contained local HTML file in an isolated, non-persistent, offscreen WKWebView
// (no Dock icon, no visible window, no external network access) at a fixed logical width and DPI scale,
// measures full document scrollHeight, captures vertical tiles to stay safely below Metal texture caps,
// stitches them seamlessly in CoreGraphics into one continuous PNG, and emits one JSON line on stdout.
// With --measure-only it captures nothing and reports the height and the tops of the `[data-u]` blocks instead.
//
// Build (compiled on demand by wxbot/infra/webrender.py into data/bin/web-render):
//   clang -O2 -fobjc-arc -Wall -Wextra -framework Cocoa -framework WebKit -framework ImageIO \
//         -framework UniformTypeIdentifiers -o web-render wxbot/infra/web_render.m

#import <Cocoa/Cocoa.h>
#import <ImageIO/ImageIO.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#import <WebKit/WebKit.h>
#include <math.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const NSTimeInterval kDefaultTimeout = 30.0;
static const CGFloat kTileLogicalHeight = 1600.0;
static const CGFloat kMaxLogicalHeight = 18000.0;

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

@interface WebRenderDelegate : NSObject <NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate>
@property (nonatomic, copy) NSString *inputPath;
@property (nonatomic, copy) NSString *outputPath;
@property (nonatomic, assign) CGFloat logicalWidth;
@property (nonatomic, assign) CGFloat scale;
@property (nonatomic, assign) CGFloat maxLogicalHeight;
@property (nonatomic, assign) NSTimeInterval timeoutSeconds;
@property (nonatomic, assign) BOOL watchStdin;
@property (nonatomic, assign) BOOL measureOnly;
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSMutableArray *eventSources;
@property (nonatomic, assign) CGFloat totalLogicalHeight;
@property (nonatomic, assign) NSInteger pixelWidth;
@property (nonatomic, assign) NSInteger pixelHeight;
@property (nonatomic, assign) CGContextRef canvas;
@property (nonatomic, assign) NSInteger tileCount;
@property (nonatomic, assign) BOOL finished;
@end

@implementation WebRenderDelegate

- (void)dealloc {
    if (_canvas) {
        CGContextRelease(_canvas);
        _canvas = NULL;
    }
}

- (void)setupSignalsAndStdin {
    __weak typeof(self) weakSelf = self;
    int sigs[] = {SIGTERM, SIGINT};
    for (size_t i = 0; i < sizeof(sigs) / sizeof(sigs[0]); i++) {
        signal(sigs[i], SIG_IGN);
        dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, (uintptr_t)sigs[i], 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(src, ^{
            [weakSelf finishWithPayload:@{@"status": @"canceled"} exitCode:1];
        });
        dispatch_resume(src);
        [self.eventSources addObject:src];
    }
    if (self.watchStdin) {
        dispatch_source_t src = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, STDIN_FILENO, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(src, ^{
            char buf[64];
            if (read(STDIN_FILENO, buf, sizeof(buf)) <= 0) {
                [weakSelf finishWithPayload:@{@"status": @"canceled"} exitCode:1];
            }
        });
        dispatch_resume(src);
        [self.eventSources addObject:src];
    }
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    self.eventSources = [NSMutableArray array];
    [self setupSignalsAndStdin];

    NSError *readErr = nil;
    NSString *html = [NSString stringWithContentsOfFile:self.inputPath encoding:NSUTF8StringEncoding error:&readErr];
    if (!html || readErr) {
        [self finishWithPayload:@{@"status": @"error", @"detail": readErr.localizedDescription ?: @"failed to read html"} exitCode:1];
        return;
    }

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    cfg.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];
    cfg.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeAll;
    WKWebpagePreferences *prefs = [[WKWebpagePreferences alloc] init];
    // Disable untrusted page scripts; native evaluateJavaScript still runs in our own measurement/tiling pass.
    prefs.allowsContentJavaScript = NO;
    cfg.defaultWebpagePreferences = prefs;

    NSRect frame = NSMakeRect(0, 0, self.logicalWidth, 100.0);
    self.window = [[NSWindow alloc] initWithContentRect:NSMakeRect(-12000, -12000, self.logicalWidth, 100.0)
                                              styleMask:NSWindowStyleMaskBorderless
                                                backing:NSBackingStoreBuffered
                                                  defer:NO];
    self.window.opaque = YES;
    self.window.backgroundColor = [NSColor whiteColor];

    self.webView = [[WKWebView alloc] initWithFrame:frame configuration:cfg];
    self.webView.navigationDelegate = self;
    self.webView.UIDelegate = self;
    self.window.contentView = self.webView;

    __weak typeof(self) weakSelf = self;
    [NSTimer scheduledTimerWithTimeInterval:self.timeoutSeconds repeats:NO block:^(NSTimer *t) {
        (void)t;
        [weakSelf finishWithPayload:@{@"status": @"timeout", @"detail": @"render timed out"} exitCode:1];
    }];

    [self.webView loadHTMLString:html baseURL:nil];
}

// Strict offline sandbox: only allow the initial about:blank document and inline data: URIs.
- (void)webView:(WKWebView *)webView decidePolicyForNavigationAction:(WKNavigationAction *)action
decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    (void)webView;
    NSURL *u = action.request.URL;
    NSString *scheme = [u.scheme lowercaseString];
    if (!u || [scheme isEqualToString:@"about"] || [scheme isEqualToString:@"data"]) {
        decisionHandler(WKNavigationActionPolicyAllow);
        return;
    }
    decisionHandler(WKNavigationActionPolicyCancel);
}

- (WKWebView *)webView:(WKWebView *)webView createWebViewWithConfiguration:(WKWebViewConfiguration *)cfg
   forNavigationAction:(WKNavigationAction *)action windowFeatures:(WKWindowFeatures *)wf {
    (void)webView; (void)cfg; (void)action; (void)wf;
    return nil;
}

- (void)webView:(WKWebView *)webView didFailProvisionalNavigation:(WKNavigation *)nav withError:(NSError *)error {
    (void)webView; (void)nav;
    if (self.finished) return;
    [self finishWithPayload:@{@"status": @"error", @"detail": error.localizedDescription ?: @"provisional navigation failed"} exitCode:1];
}

- (void)webView:(WKWebView *)webView didFailNavigation:(WKNavigation *)nav withError:(NSError *)error {
    (void)webView; (void)nav;
    if (self.finished) return;
    [self finishWithPayload:@{@"status": @"error", @"detail": error.localizedDescription ?: @"navigation failed"} exitCode:1];
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    (void)webView; (void)navigation;
    if (self.finished) return;

    __weak typeof(self) weakSelf = self;
    // Allow CoreText font layout & SVG sizing to settle, then measure exact document height.
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.12 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) self = weakSelf;
        if (!self || self.finished) return;
        NSString *measureJS =
            @"(function(){"
            @"  document.documentElement.style.overflow = 'hidden';"
            @"  if (document.body) { document.body.style.overflow = 'visible'; }"
            @"  const root = document.getElementById('report-root');"
            @"  if (root) {"
            @"    const r = root.getBoundingClientRect();"
            @"    return Math.ceil(Math.max(r.height, root.scrollHeight));"
            @"  }"
            @"  const bH = document.body ? Math.ceil(document.body.scrollHeight) : 0;"
            @"  const dH = Math.ceil(document.documentElement.scrollHeight || 0);"
            @"  return Math.max(bH, dH);"
            @"})()";
        [self.webView evaluateJavaScript:measureJS completionHandler:^(id res, NSError *err) {
            __strong typeof(weakSelf) s = weakSelf;
            if (!s || s.finished) return;
            if (err) {
                [s finishWithPayload:@{@"status": @"error", @"detail": err.localizedDescription ?: @"measure failed"} exitCode:1];
                return;
            }
            CGFloat measured = [res isKindOfClass:[NSNumber class]] ? [res doubleValue] : 0.0;
            if (measured < 1.0) {
                [s finishWithPayload:@{@"status": @"error", @"detail": @"rendered document has zero height"} exitCode:1];
                return;
            }
            if (s.measureOnly) {
                [s emitMeasureWithHeight:ceil(measured)];
                return;
            }
            if (measured > s.maxLogicalHeight) {
                measured = s.maxLogicalHeight;
            }
            s.totalLogicalHeight = ceil(measured);
            [s startCapture];
        }];
    });
}

// --measure-only: report the document height and the top of every `[data-u]` element (relative to #report-root,
// in document order) without capturing, so the caller can paginate at block boundaries before rendering.
- (void)emitMeasureWithHeight:(CGFloat)height {
    NSString *unitsJS =
        @"(function(){"
        @"  const root = document.getElementById('report-root') || document.body;"
        @"  const top0 = root.getBoundingClientRect().top;"
        @"  return Array.from(document.querySelectorAll('[data-u]')).map(function(el){"
        @"    return Math.round((el.getBoundingClientRect().top - top0) * 10) / 10; });"
        @"})()";
    __weak typeof(self) weakSelf = self;
    [self.webView evaluateJavaScript:unitsJS completionHandler:^(id res, NSError *err) {
        __strong typeof(weakSelf) s = weakSelf;
        if (!s || s.finished) return;
        if (err) {
            [s finishWithPayload:@{@"status": @"error", @"detail": err.localizedDescription ?: @"unit measure failed"} exitCode:1];
            return;
        }
        NSArray *units = [res isKindOfClass:[NSArray class]] ? res : @[];
        [s finishWithPayload:@{
            @"status": @"ok",
            @"logical_width": @((NSInteger)llround(s.logicalWidth)),
            @"logical_height": @((NSInteger)llround(height)),
            @"units": units,
        } exitCode:0];
    }];
}

- (void)startCapture {
    // Auto-adapt scale on ultra-tall reports so physical height & pixel area stay safely within
    // WeChat / agent-wechat's image_decode_limit (880x17634 = 15.5 MP works; 880x24146 = 21.2 MP hits limit).
    const CGFloat kMaxPhysicalHeight = 17200.0;
    const CGFloat kMaxPhysicalPixels = 15000000.0;
    CGFloat effScale = self.scale;
    if (self.totalLogicalHeight * effScale > kMaxPhysicalHeight) {
        effScale = kMaxPhysicalHeight / self.totalLogicalHeight;
    }
    CGFloat logicalArea = self.logicalWidth * self.totalLogicalHeight;
    if (logicalArea > 0.0 && logicalArea * effScale * effScale > kMaxPhysicalPixels) {
        effScale = sqrt(kMaxPhysicalPixels / logicalArea);
    }
    if (effScale < 1.0) {
        effScale = 1.0;
    }
    self.pixelWidth = (NSInteger)llround(self.logicalWidth * effScale);
    if (self.pixelWidth < 1) self.pixelWidth = 1;
    // Lock scale to exact pixelWidth / logicalWidth ratio so WKSnapshotConfiguration snapshotWidth matches tile heights.
    self.scale = (CGFloat)self.pixelWidth / self.logicalWidth;
    self.pixelHeight = (NSInteger)llround(self.totalLogicalHeight * self.scale);
    if (self.pixelWidth <= 0 || self.pixelHeight <= 0) {
        [self finishWithPayload:@{@"status": @"error", @"detail": @"invalid output pixel size"} exitCode:1];
        return;
    }

    // Resize webView height to min(totalLogicalHeight, kTileLogicalHeight) so short docs capture in 1 tile.
    CGFloat viewH = MIN(self.totalLogicalHeight, kTileLogicalHeight);
    [self.window setContentSize:NSMakeSize(self.logicalWidth, viewH)];
    self.webView.frame = NSMakeRect(0, 0, self.logicalWidth, viewH);

    CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    self.canvas = CGBitmapContextCreate(
        NULL,
        (size_t)self.pixelWidth,
        (size_t)self.pixelHeight,
        8,
        (size_t)self.pixelWidth * 4,
        cs,
        kCGImageAlphaPremultipliedLast | kCGBitmapByteOrder32Big
    );
    CGColorSpaceRelease(cs);
    if (!self.canvas) {
        [self finishWithPayload:@{@"status": @"error", @"detail": @"failed to allocate bitmap canvas"} exitCode:1];
        return;
    }
    CGContextSetInterpolationQuality(self.canvas, kCGInterpolationHigh);
    // Solid paper-white fallback fill
    CGContextSetRGBFillColor(self.canvas, 1.0, 1.0, 1.0, 1.0);
    CGContextFillRect(self.canvas, CGRectMake(0, 0, self.pixelWidth, self.pixelHeight));

    self.tileCount = 0;
    [self captureTileAtY:0.0];
}

- (void)captureTileAtY:(CGFloat)y {
    if (self.finished) return;
    if (y >= self.totalLogicalHeight - 0.5) {
        [self writeOutputPNG];
        return;
    }
    CGFloat sliceH = MIN(kTileLogicalHeight, self.totalLogicalHeight - y);
    NSString *shiftJS = [NSString stringWithFormat:
        @"(function(){"
        @"  const el = document.getElementById('report-root') || document.body;"
        @"  if (el) { el.style.transform = 'translate3d(0,' + (%d) + 'px,0)'; }"
        @"  return true;"
        @"})()",
        -(int)llround(y)];

    __weak typeof(self) weakSelf = self;
    [self.webView evaluateJavaScript:shiftJS completionHandler:^(id res, NSError *err) {
        (void)res;
        __strong typeof(weakSelf) self = weakSelf;
        if (!self || self.finished) return;
        if (err) {
            [self finishWithPayload:@{@"status": @"error", @"detail": err.localizedDescription ?: @"tile transform failed"} exitCode:1];
            return;
        }
        // Wait briefly for WebKit compositor commit before taking the snapshot.
        int64_t delayNs = (int64_t)((self.tileCount == 0 ? 0.10 : 0.05) * NSEC_PER_SEC);
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, delayNs), dispatch_get_main_queue(), ^{
            __strong typeof(weakSelf) s = weakSelf;
            if (!s || s.finished) return;
            WKSnapshotConfiguration *snapCfg = [[WKSnapshotConfiguration alloc] init];
            snapCfg.rect = NSMakeRect(0, 0, s.logicalWidth, sliceH);
            // Request exact target pixel width so 2x/3x output stays razor-sharp even on headless/1x displays.
            snapCfg.snapshotWidth = @(s.pixelWidth);
            snapCfg.afterScreenUpdates = YES;
            [s.webView takeSnapshotWithConfiguration:snapCfg completionHandler:^(NSImage *image, NSError *snapErr) {
                __strong typeof(weakSelf) st = weakSelf;
                if (!st || st.finished) return;
                if (snapErr || !image) {
                    [st finishWithPayload:@{@"status": @"error", @"detail": snapErr.localizedDescription ?: @"snapshot returned nil"} exitCode:1];
                    return;
                }
                CGImageRef cgImg = [image CGImageForProposedRect:NULL context:nil hints:nil];
                if (!cgImg) {
                    [st finishWithPayload:@{@"status": @"error", @"detail": @"failed to obtain CGImage from snapshot"} exitCode:1];
                    return;
                }
                NSInteger yPx = (NSInteger)llround(y * st.scale);
                NSInteger nextYPx = (NSInteger)llround((y + sliceH) * st.scale);
                if (nextYPx > st.pixelHeight) nextYPx = st.pixelHeight;
                NSInteger hPx = nextYPx - yPx;
                if (hPx > 0) {
                    // CoreGraphics origin is bottom-left; flip y from top-down document space.
                    CGRect dst = CGRectMake(0, st.pixelHeight - nextYPx, st.pixelWidth, hPx);
                    CGContextDrawImage(st.canvas, dst, cgImg);
                }
                st.tileCount += 1;
                [st captureTileAtY:(y + sliceH)];
            }];
        });
    }];
}

- (void)writeOutputPNG {
    CGImageRef fullImg = CGBitmapContextCreateImage(self.canvas);
    if (!fullImg) {
        [self finishWithPayload:@{@"status": @"error", @"detail": @"failed to create final CGImage"} exitCode:1];
        return;
    }
    NSMutableData *pngData = [NSMutableData data];
    CGImageDestinationRef dest = CGImageDestinationCreateWithData(
        (__bridge CFMutableDataRef)pngData,
        (__bridge CFStringRef)UTTypePNG.identifier,
        1,
        NULL
    );
    if (!dest) {
        CGImageRelease(fullImg);
        [self finishWithPayload:@{@"status": @"error", @"detail": @"failed to create PNG destination"} exitCode:1];
        return;
    }
    CGImageDestinationAddImage(dest, fullImg, NULL);
    BOOL ok = CGImageDestinationFinalize(dest);
    CFRelease(dest);
    CGImageRelease(fullImg);
    if (!ok || pngData.length == 0) {
        [self finishWithPayload:@{@"status": @"error", @"detail": @"PNG encoding failed"} exitCode:1];
        return;
    }
    NSError *writeErr = nil;
    if (![pngData writeToFile:self.outputPath options:NSDataWritingAtomic error:&writeErr]) {
        [self finishWithPayload:@{@"status": @"error", @"detail": writeErr.localizedDescription ?: @"failed to write PNG"} exitCode:1];
        return;
    }
    [self finishWithPayload:@{
        @"status": @"ok",
        @"width": @(self.pixelWidth),
        @"height": @(self.pixelHeight),
        @"logical_width": @((NSInteger)llround(self.logicalWidth)),
        @"logical_height": @((NSInteger)llround(self.totalLogicalHeight)),
        @"tiles": @(self.tileCount),
        @"bytes": @(pngData.length),
    } exitCode:0];
}

- (void)finishWithPayload:(NSDictionary *)payload exitCode:(int)code {
    if (self.finished) return;
    self.finished = YES;
    [self.webView stopLoading];
    emitJSON(payload);
    exit(code);
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *inputPath = nil, *outputPath = nil;
        CGFloat width = 440.0;
        CGFloat scale = 2.0;
        CGFloat maxHeight = kMaxLogicalHeight;
        NSTimeInterval timeout = kDefaultTimeout;
        BOOL watchStdin = NO;
        BOOL measureOnly = NO;

        for (int i = 1; i < argc; i++) {
            if      (!strcmp(argv[i], "--input")      && i + 1 < argc) inputPath = @(argv[++i]);
            else if (!strcmp(argv[i], "--output")     && i + 1 < argc) outputPath = @(argv[++i]);
            else if (!strcmp(argv[i], "--width")      && i + 1 < argc) width = atof(argv[++i]);
            else if (!strcmp(argv[i], "--scale")      && i + 1 < argc) scale = atof(argv[++i]);
            else if (!strcmp(argv[i], "--max-height") && i + 1 < argc) maxHeight = atof(argv[++i]);
            else if (!strcmp(argv[i], "--timeout")    && i + 1 < argc) timeout = atof(argv[++i]);
            else if (!strcmp(argv[i], "--watch-stdin")) watchStdin = YES;
            else if (!strcmp(argv[i], "--measure-only")) measureOnly = YES;
        }

        if (inputPath.length == 0 || (outputPath.length == 0 && !measureOnly)
            || width < 240.0 || width > 2000.0
            || scale < 1.0 || scale > 4.0
            || maxHeight < 400.0 || maxHeight > 30000.0) {
            emitJSON(@{@"status": @"error", @"detail": @"invalid arguments"});
            return 2;
        }
        if (timeout < 3.0 || timeout > 120.0) timeout = kDefaultTimeout;

        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyProhibited];
        WebRenderDelegate *delegate = [[WebRenderDelegate alloc] init];
        delegate.inputPath = inputPath;
        delegate.outputPath = outputPath;
        delegate.logicalWidth = width;
        delegate.scale = scale;
        delegate.maxLogicalHeight = maxHeight;
        delegate.timeoutSeconds = timeout;
        delegate.watchStdin = watchStdin;
        delegate.measureOnly = measureOnly;
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
