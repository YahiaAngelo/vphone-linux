/* Hand-written declarations for the Darwin arm64 ABI used by this example.
 * These are not an SDK. Declare the exact types/ownership of any new API before calling it. */
#pragma once

typedef _Bool BOOL;
typedef long NSInteger;
typedef unsigned long NSUInteger;
typedef double CGFloat;
typedef struct { CGFloat x, y; } CGPoint;
typedef struct { CGFloat width, height; } CGSize;
typedef struct { CGPoint origin; CGSize size; } CGRect;

@class NSString, NSDictionary, UIApplication, UIColor, UIFont, UIWindowScene;
@class UIScene, UISceneSession, UISceneConnectionOptions, UIWindow;

@protocol UIApplicationDelegate
@optional
- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)options;
@end

@protocol UISceneDelegate
@optional
- (void)scene:(UIScene *)scene willConnectToSession:(UISceneSession *)session
      options:(UISceneConnectionOptions *)options;
@end

@protocol UIWindowSceneDelegate <UISceneDelegate>
@optional
@property(nonatomic, strong) UIWindow *window;
@end

/* Subclass ivars start after NSObject's isa word, not at offset zero. */
__attribute__((objc_root_class))
@interface NSObject {
    Class isa;
}
+ (instancetype)alloc;
+ (instancetype)new;
+ (Class)class;
@end

@interface NSString : NSObject
+ (instancetype)stringWithFormat:(NSString *)format, ...;
@end

@interface UIColor : NSObject
+ (UIColor *)colorWithRed:(CGFloat)red green:(CGFloat)green blue:(CGFloat)blue alpha:(CGFloat)alpha;
+ (UIColor *)whiteColor;
@end

@interface UIFont : NSObject
+ (UIFont *)boldSystemFontOfSize:(CGFloat)size;
@end

@interface UIView : NSObject
- (instancetype)initWithFrame:(CGRect)frame;
- (void)addSubview:(UIView *)view;
@property(nonatomic, readonly) CGRect bounds;
@property(nonatomic, strong) UIColor *backgroundColor;
@property(nonatomic) NSUInteger autoresizingMask;
@property(nonatomic, copy) NSString *accessibilityIdentifier;
@end

@interface UILabel : UIView
@property(nonatomic, copy) NSString *text;
@property(nonatomic, strong) UIColor *textColor;
@property(nonatomic, strong) UIFont *font;
@property(nonatomic) NSInteger textAlignment;
@end

@interface UIControl : UIView
- (void)addTarget:(id)target action:(SEL)action forControlEvents:(NSUInteger)events;
@end

@interface UIButton : UIControl
+ (instancetype)buttonWithType:(NSInteger)buttonType;
- (void)setTitle:(NSString *)title forState:(NSUInteger)state;
- (void)setTitleColor:(UIColor *)color forState:(NSUInteger)state;
@property(nonatomic) CGRect frame;
@property(nonatomic, readonly) UILabel *titleLabel;
@end

@interface UIViewController : NSObject
@property(nonatomic, strong) UIView *view;
@end

@interface UIWindow : UIView
- (instancetype)initWithWindowScene:(UIWindowScene *)windowScene;
- (void)makeKeyAndVisible;
@property(nonatomic, strong) UIViewController *rootViewController;
@end

extern NSString *NSStringFromClass(Class cls);
extern void NSLog(NSString *format, ...);
extern int UIApplicationMain(int argc, char **argv, NSString *principalClassName, NSString *delegateClassName);
