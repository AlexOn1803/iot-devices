# Методи, які викликає панель хаба з JavaScript (window.HubApp)
-keepclassmembers class ua.madeisy.hub.Bridge {
    @android.webkit.JavascriptInterface <methods>;
}
-keepattributes JavascriptInterface
-dontwarn org.json.**
