package org.aisha.aisha;

import android.annotation.SuppressLint;
import android.os.Bundle;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.Button;
import android.widget.TextView;
import android.widget.LinearLayout;
import android.widget.Toast;
import androidx.appcompat.app.AppCompatActivity;

public class MainActivity extends AppCompatActivity {

    private WebView webView;
    private EditText urlInput;
    private TextView statusView;
    private String defaultUrl = "http://192.168.1.7:8756";

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // Main layout
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setPadding(16, 16, 16, 16);

        // URL input bar
        LinearLayout urlBar = new LinearLayout(this);
        urlBar.setOrientation(LinearLayout.HORIZONTAL);

        urlInput = new EditText(this);
        urlInput.setText(defaultUrl);
        LinearLayout.LayoutParams urlParams = new LinearLayout.LayoutParams(
                0, LinearLayout.LayoutParams.WRAP_CONTENT, 1.0f);
        urlParams.setMargins(0, 0, 8, 0);
        urlInput.setLayoutParams(urlParams);

        Button goBtn = new Button(this);
        goBtn.setText("Connect");
        LinearLayout.LayoutParams btnParams = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);

        urlBar.addView(urlInput);
        urlBar.addView(goBtn);

        // Status text
        statusView = new TextView(this);
        statusView.setText("Connecting...");
        statusView.setTextSize(14);

        // WebView
        webView = new WebView(this);
        WebSettings webSettings = webView.getSettings();
        webSettings.setJavaScriptEnabled(true);
        webSettings.setDomStorageEnabled(true);
        webSettings.setAllowFileAccessFromFileURLs(true);
        webSettings.setAllowUniversalAccessFromFileURLs(true);
        webSettings.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                statusView.setText("Loaded: " + url);
            }

            @Override
            public void onReceivedError(WebView view, int errorCode,
                    String description, String failingUrl) {
                statusView.setText("Error: " + description);
                Toast.makeText(MainActivity.this,
                        "Failed to load " + failingUrl + ": " + description,
                        Toast.LENGTH_LONG).show();
            }
        });

        layout.addView(urlBar);
        layout.addView(statusView);
        layout.addView(webView);

        // Fill remaining space with WebView
        LinearLayout.LayoutParams webParams = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                0, 1.0f);
        webView.setLayoutParams(webParams);

        setContentView(layout);

        // Load URL
        loadUrl(defaultUrl);

        // Connect button
        goBtn.setOnClickListener(v -> {
            String url = urlInput.getText().toString().trim();
            if (!url.startsWith("http://") && !url.startsWith("https://")) {
                url = "http://" + url;
                urlInput.setText(url);
            }
            loadUrl(url);
        });
    }

    private void loadUrl(String url) {
        statusView.setText("Loading " + url + "...");
        webView.loadUrl(url);
    }

    @Override
    public void onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
