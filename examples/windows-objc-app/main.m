#import "UIKitLite.h"

enum {
    UIViewAutoresizingFlexibleLeftMargin = 1 << 0,
    UIViewAutoresizingFlexibleRightMargin = 1 << 2,
    UIViewAutoresizingFlexibleTopMargin = 1 << 3,
    UIViewAutoresizingFlexibleBottomMargin = 1 << 5,
    NSTextAlignmentCenter = 1,
    UIButtonTypeSystem = 1,
    UIControlStateNormal = 0,
    UIControlEventTouchUpInside = 1 << 6,
};

@interface TapCounter : UIViewController
- (void)showCounterInBounds:(CGRect)bounds;
@end

@implementation TapCounter {
    UILabel *_countLabel;
    NSUInteger _taps;
}

- (void)showCounterInBounds:(CGRect)bounds
{
    const CGFloat x = bounds.size.width / 2;
    const CGFloat y = bounds.size.height / 2;
    const NSUInteger centered = UIViewAutoresizingFlexibleLeftMargin | UIViewAutoresizingFlexibleRightMargin |
        UIViewAutoresizingFlexibleTopMargin | UIViewAutoresizingFlexibleBottomMargin;
    UIView *view = [[UIView alloc] initWithFrame:bounds];
    view.backgroundColor = [UIColor colorWithRed:0.08 green:0.16 blue:0.30 alpha:1.0];

    _countLabel = [[UILabel alloc] initWithFrame:(CGRect){{x - 140, y - 62}, {280, 48}}];
    _countLabel.text = @"Taps: 0";
    _countLabel.textColor = [UIColor whiteColor];
    _countLabel.font = [UIFont boldSystemFontOfSize:36];
    _countLabel.textAlignment = NSTextAlignmentCenter;
    _countLabel.autoresizingMask = centered;
    _countLabel.accessibilityIdentifier = @"tap-count";
    [view addSubview:_countLabel];

    UIButton *button = [UIButton buttonWithType:UIButtonTypeSystem];
    button.frame = (CGRect){{x - 90, y + 8}, {180, 56}};
    button.autoresizingMask = centered;
    button.backgroundColor = [UIColor colorWithRed:0.14 green:0.37 blue:0.79 alpha:1.0];
    button.titleLabel.font = [UIFont boldSystemFontOfSize:24];
    button.accessibilityIdentifier = @"tap-button";
    [button setTitle:@"Tap me" forState:UIControlStateNormal];
    [button setTitleColor:[UIColor whiteColor] forState:UIControlStateNormal];
    [button addTarget:self action:@selector(tap:) forControlEvents:UIControlEventTouchUpInside];
    [view addSubview:button];
    self.view = view;
}

- (void)tap:(UIButton *)sender
{
    (void)sender;
    _countLabel.text = [NSString stringWithFormat:@"Taps: %lu", ++_taps];
    NSLog(@"VPhoneObjC: tapped %lu", _taps);
}
@end

@interface VPhoneObjCAppDelegate : NSObject <UIApplicationDelegate>
@end

@implementation VPhoneObjCAppDelegate
- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)options
{
    (void)application;
    (void)options;
    NSLog(@"VPhoneObjC: starting");
    return 1;
}
@end

@interface VPhoneObjCSceneDelegate : NSObject <UIWindowSceneDelegate>
@property(nonatomic, strong) UIWindow *window;
@end

@implementation VPhoneObjCSceneDelegate
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session
      options:(UISceneConnectionOptions *)options
{
    (void)session;
    (void)options;
    self.window = [[UIWindow alloc] initWithWindowScene:(UIWindowScene *)scene];
    TapCounter *controller = [TapCounter new];
    [controller showCounterInBounds:self.window.bounds];
    self.window.rootViewController = controller;
    [self.window makeKeyAndVisible];
    NSLog(@"VPhoneObjC: counter ready");
}
@end

int main(int argc, char **argv)
{
    @autoreleasepool {
        return UIApplicationMain(argc, argv, (NSString *)0, NSStringFromClass([VPhoneObjCAppDelegate class]));
    }
}
