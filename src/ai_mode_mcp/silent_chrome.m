// Injected into an ad-hoc-signed Chrome for Testing browser process on macOS.
// Hides the Dock/Cmd-Tab presence and keeps all browser windows ordered out,
// while leaving the page rendering in normal headful mode (not --headless).
#import <Cocoa/Cocoa.h>
#import <objc/runtime.h>
#import <stdlib.h>

static IMP g_orig_setActivationPolicy = NULL;
static void (*g_orig_orderOut)(id, SEL, id) = NULL;
static void (*g_orig_setAlpha)(id, SEL, CGFloat) = NULL;

static BOOL silent_setActivationPolicy(id self, SEL _cmd, NSInteger policy) {
    (void)policy;
    if (!g_orig_setActivationPolicy) return NO;
    return ((BOOL (*)(id, SEL, NSInteger))g_orig_setActivationPolicy)(
        self, _cmd, NSApplicationActivationPolicyAccessory);
}

static void silent_activateIgnoringOtherApps(id self, SEL _cmd, BOOL flag) {
    (void)self;
    (void)_cmd;
    (void)flag;
}

static void silent_setAlpha(id self, SEL _cmd, CGFloat value) {
    (void)value;
    if (g_orig_setAlpha) g_orig_setAlpha(self, _cmd, 0.0);
}

static void silent_orderOutNow(id self) {
    if (g_orig_orderOut) g_orig_orderOut(self, @selector(orderOut:), nil);
}

static void silent_makeKeyAndOrderFront(id self, SEL _cmd, id sender) {
    (void)_cmd;
    (void)sender;
    silent_orderOutNow(self);
}

static void silent_orderFront(id self, SEL _cmd, id sender) {
    (void)_cmd;
    (void)sender;
    silent_orderOutNow(self);
}

static void silent_orderFrontRegardless(id self, SEL _cmd) {
    (void)_cmd;
    silent_orderOutNow(self);
}

static void swizzle(Class cls, SEL sel, IMP newImp) {
    Method method = class_getInstanceMethod(cls, sel);
    if (method) method_setImplementation(method, newImp);
}

__attribute__((constructor)) static void silent_chrome_init(void) {
    // Only the main browser process gets this library. Children must launch
    // normally, so they do not inherit DYLD_INSERT_LIBRARIES.
    unsetenv("DYLD_INSERT_LIBRARIES");

    Class appClass = objc_getClass("NSApplication");
    if (appClass) {
        Method policyMethod =
            class_getInstanceMethod(appClass, @selector(setActivationPolicy:));
        if (policyMethod) {
            g_orig_setActivationPolicy =
                method_setImplementation(
                    policyMethod, (IMP)silent_setActivationPolicy
                );
        }
        swizzle(
            appClass,
            @selector(activateIgnoringOtherApps:),
            (IMP)silent_activateIgnoringOtherApps
        );
    }

    Class winClass = objc_getClass("NSWindow");
    if (winClass) {
        Method orderOutMethod =
            class_getInstanceMethod(winClass, @selector(orderOut:));
        if (orderOutMethod) {
            g_orig_orderOut =
                (void (*)(id, SEL, id))method_getImplementation(orderOutMethod);
        }
        Method alphaMethod =
            class_getInstanceMethod(winClass, @selector(setAlphaValue:));
        if (alphaMethod) {
            g_orig_setAlpha =
                (void (*)(id, SEL, CGFloat))method_setImplementation(
                    alphaMethod, (IMP)silent_setAlpha
                );
        }
        swizzle(
            winClass,
            @selector(makeKeyAndOrderFront:),
            (IMP)silent_makeKeyAndOrderFront
        );
        swizzle(winClass, @selector(orderFront:), (IMP)silent_orderFront);
        swizzle(
            winClass,
            @selector(orderFrontRegardless),
            (IMP)silent_orderFrontRegardless
        );
    }

    dispatch_async(dispatch_get_main_queue(), ^{
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    });
}
