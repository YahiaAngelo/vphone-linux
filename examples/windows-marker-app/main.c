/* The small subset of the Darwin arm64 ABI this example uses. */
typedef struct objc_object *Id;
typedef struct objc_class *Class;
typedef struct objc_selector *SEL;
typedef struct objc_protocol Protocol;
typedef void (*IMP)(void);
typedef _Bool BOOL;
typedef long NSInteger;
typedef unsigned long NSUInteger;
typedef double CGFloat;
typedef struct {
    struct { CGFloat x, y; } origin;
    struct { CGFloat width, height; } size;
} CGRect;

extern void objc_msgSend(void);
extern Class objc_getClass(const char *name);
extern SEL sel_registerName(const char *name);
extern Protocol *objc_getProtocol(const char *name);
extern Class objc_allocateClassPair(Class superclass, const char *name, unsigned long extra_bytes);
extern void objc_registerClassPair(Class cls);
extern BOOL class_addProtocol(Class cls, Protocol *protocol);
extern BOOL class_addMethod(Class cls, SEL selector, IMP implementation, const char *types);
extern Id NSStringFromClass(Class cls);
extern int UIApplicationMain(int argc, char **argv, Id principal_class_name, Id delegate_class_name);

/* Keep every objc_msgSend call nonvariadic and typed; CGRect is passed in FP registers. */
static Id send_id(Id receiver, const char *selector)
{
    return ((Id (*)(Id, SEL))objc_msgSend)(receiver, sel_registerName(selector));
}

static void send_void(Id receiver, const char *selector)
{
    ((void (*)(Id, SEL))objc_msgSend)(receiver, sel_registerName(selector));
}

static void send_object(Id receiver, const char *selector, Id argument)
{
    ((void (*)(Id, SEL, Id))objc_msgSend)(receiver, sel_registerName(selector), argument);
}

static CGRect bounds(Id receiver)
{
    return ((CGRect (*)(Id, SEL))objc_msgSend)(receiver, sel_registerName("bounds"));
}

static Id new_view(const char *class_name, CGRect frame)
{
    Id view = send_id((Id)objc_getClass(class_name), "alloc");
    return ((Id (*)(Id, SEL, CGRect))objc_msgSend)(view, sel_registerName("initWithFrame:"), frame);
}

enum {
    TextAlignmentCenter = 1,
    FlexibleWidthAndHeight = (1 << 1) | (1 << 4),
};

/* One legacy app window, kept alive for the process lifetime. */
static Id app_window;

static Id window(Id self, SEL cmd)
{
    (void)self;
    (void)cmd;
    return app_window;
}

static BOOL did_finish_launching(Id self, SEL cmd, Id application, Id options)
{
    (void)self;
    (void)cmd;
    (void)application;
    (void)options;

    Id screen = send_id((Id)objc_getClass("UIScreen"), "mainScreen");
    CGRect screen_bounds = bounds(screen);
    app_window = new_view("UIWindow", screen_bounds);
    Id controller = send_id((Id)objc_getClass("UIViewController"), "new");
    Id view = new_view("UIView", screen_bounds);
    Id label = new_view("UILabel", bounds(view));

    Id colors = (Id)objc_getClass("UIColor");
    Id green = ((Id (*)(Id, SEL, CGFloat, CGFloat, CGFloat, CGFloat))objc_msgSend)(
        colors, sel_registerName("colorWithRed:green:blue:alpha:"), 0.0, 0.44, 0.16, 1.0);
    send_object(view, "setBackgroundColor:", green);
    send_object(label, "setTextColor:", send_id(colors, "whiteColor"));

    Id text = ((Id (*)(Id, SEL, const char *))objc_msgSend)(
        (Id)objc_getClass("NSString"), sel_registerName("stringWithUTF8String:"), "VPHONE-WINDOWS-OK");
    Id font = ((Id (*)(Id, SEL, CGFloat))objc_msgSend)(
        (Id)objc_getClass("UIFont"), sel_registerName("boldSystemFontOfSize:"), 28.0);
    send_object(label, "setText:", text);
    send_object(label, "setFont:", font);
    ((void (*)(Id, SEL, NSInteger))objc_msgSend)(
        label, sel_registerName("setTextAlignment:"), TextAlignmentCenter);
    ((void (*)(Id, SEL, NSUInteger))objc_msgSend)(
        label, sel_registerName("setAutoresizingMask:"), FlexibleWidthAndHeight);

    send_object(view, "addSubview:", label);
    send_object(controller, "setView:", view);
    send_object(app_window, "setRootViewController:", controller);
    send_void(app_window, "makeKeyAndVisible");

    send_void(label, "release");
    send_void(view, "release");
    send_void(controller, "release");
    return 1;
}

int main(int argc, char **argv)
{
    Class delegate = objc_allocateClassPair(objc_getClass("NSObject"), "VPhoneMarkerDelegate", 0);
    if (!delegate) {
        return 2;
    }
    /* UIKit finds the delegate's methods by selector, so the protocol is only declarative. On
     * iOS 26.6.2 (23G90) this lookup can fail at this point; adopt the protocol only when found. */
    Protocol *protocol = objc_getProtocol("UIApplicationDelegate");
    if (protocol) {
        class_addProtocol(delegate, protocol);
    }
    if (!class_addMethod(delegate, sel_registerName("window"), (IMP)window, "@@:")) {
        return 3;
    }
    if (!class_addMethod(delegate, sel_registerName("application:didFinishLaunchingWithOptions:"),
                         (IMP)did_finish_launching, "B@:@@")) {
        return 4;
    }
    objc_registerClassPair(delegate);

    Id pool = send_id((Id)objc_getClass("NSAutoreleasePool"), "new");
    int result = UIApplicationMain(argc, argv, (Id)0, NSStringFromClass(delegate));
    send_void(pool, "drain");
    return result;
}
