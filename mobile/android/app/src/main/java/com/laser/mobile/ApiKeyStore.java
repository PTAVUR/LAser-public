package com.laser.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.SecureRandom;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * API Key 的安全存储：和配对码一样用 Android Keystore 的 AES-GCM 加密。
 * 旧版本把 Key 明文放在 `laser` 的 `api_key` 键里；load() 会自动迁移。
 */
final class ApiKeyStore {

    private static final String SECURE_PREFS = "laser_secure";
    private static final String OLD_PREFS = "laser";
    private static final String KEY = "api_key_enc";
    private static final String OLD_KEY = "api_key";
    private static final String ALIAS = "laser_api_key";
    private static final String TRANSFORMATION = "AES/GCM/NoPadding";
    private static final int IV_BYTES = 12;
    private static final int TAG_BITS = 128;

    private ApiKeyStore() { }

    static synchronized void save(Context c, String value) {
        String v = value == null ? "" : value.trim();
        Context app = c.getApplicationContext();
        SharedPreferences secure = app.getSharedPreferences(SECURE_PREFS, Context.MODE_PRIVATE);
        SharedPreferences old = app.getSharedPreferences(OLD_PREFS, Context.MODE_PRIVATE);
        if (v.isEmpty()) {
            secure.edit().remove(KEY).commit();
            old.edit().remove(OLD_KEY).commit();
            return;
        }
        try {
            byte[] iv = new byte[IV_BYTES];
            new SecureRandom().nextBytes(iv);
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.ENCRYPT_MODE, key(), new GCMParameterSpec(TAG_BITS, iv));
            byte[] enc = cipher.doFinal(v.getBytes(StandardCharsets.UTF_8));
            String packed = Base64.encodeToString(iv, Base64.NO_WRAP) + ":"
                    + Base64.encodeToString(enc, Base64.NO_WRAP);
            if (!secure.edit().putString(KEY, packed).commit()) {
                throw new IllegalStateException("写入 API Key 密文失败");
            }
            old.edit().remove(OLD_KEY).commit();
        } catch (Exception e) {
            // 保留旧密文；密钥损坏会在 load() 解密失败时统一重置。
            android.util.Log.e("LAserKey", "Keystore 加密 API Key 失败，保留旧值", e);
        }
    }

    static synchronized String load(Context c) {
        Context app = c.getApplicationContext();
        SharedPreferences secure = app.getSharedPreferences(SECURE_PREFS, Context.MODE_PRIVATE);
        String packed = secure.getString(KEY, "");
        if (packed != null && !packed.isEmpty()) {
            try {
                String[] parts = packed.split(":", 2);
                byte[] iv = Base64.decode(parts[0], Base64.NO_WRAP);
                byte[] enc = Base64.decode(parts[1], Base64.NO_WRAP);
                Cipher cipher = Cipher.getInstance(TRANSFORMATION);
                cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(TAG_BITS, iv));
                return new String(cipher.doFinal(enc), StandardCharsets.UTF_8);
            } catch (Exception e) {
                android.util.Log.e("LAserKey", "Keystore 解密 API Key 失败，按未设置处理", e);
                secure.edit().remove(KEY).commit();
                resetKey();
            }
        }
        SharedPreferences old = app.getSharedPreferences(OLD_PREFS, Context.MODE_PRIVATE);
        String legacy = old.getString(OLD_KEY, "");
        if (legacy != null && !legacy.isEmpty()) {
            save(app, legacy);
            return legacy;
        }
        return "";
    }

    static synchronized void clear(Context c) {
        Context app = c.getApplicationContext();
        app.getSharedPreferences(SECURE_PREFS, Context.MODE_PRIVATE)
                .edit().remove(KEY).commit();
        app.getSharedPreferences(OLD_PREFS, Context.MODE_PRIVATE)
                .edit().remove(OLD_KEY).commit();
    }

    private static SecretKey key() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        if (ks.containsAlias(ALIAS)) {
            java.security.Key k = ks.getKey(ALIAS, null);
            if (k instanceof SecretKey) return (SecretKey) k;
            ks.deleteEntry(ALIAS);
        }
        KeyGenerator gen = KeyGenerator.getInstance(
                KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        gen.init(new KeyGenParameterSpec.Builder(
                ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setUserAuthenticationRequired(false)
                .build());
        return gen.generateKey();
    }

    private static void resetKey() {
        try {
            KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
            ks.load(null);
            if (ks.containsAlias(ALIAS)) ks.deleteEntry(ALIAS);
        } catch (Exception ignored) { }
    }
}
