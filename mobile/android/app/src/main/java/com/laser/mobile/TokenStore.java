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
 * 配对码的安全存储。
 *
 * 无缝切换需要保留配对码（切到另一个 origin 时要重新登录），但
 * SharedPreferences 明文保存等于把长期钥匙放在应用私有目录。这里用
 * Android Keystore 里的 AES-GCM 密钥加密后再落盘；密钥不可导出。
 *
 * 兼容旧版本：旧版本把密文/明文放在 `laser` 的 `token` 键里，load()
 * 会读一次并迁移到新存储，然后清掉旧键。
 */
final class TokenStore {

    private static final String SECURE_PREFS = "laser_secure";
    private static final String OLD_PREFS = "laser";
    private static final String KEY = "pair_token";
    private static final String OLD_KEY = "token";
    private static final String ALIAS = "laser_pair_token";
    private static final String TRANSFORMATION = "AES/GCM/NoPadding";
    private static final int IV_BYTES = 12;
    private static final int TAG_BITS = 128;

    private TokenStore() { }

    static synchronized void save(Context c, String token) {
        String value = token == null ? "" : token.trim();
        Context app = c.getApplicationContext();
        SharedPreferences secure = app.getSharedPreferences(SECURE_PREFS, Context.MODE_PRIVATE);
        SharedPreferences old = app.getSharedPreferences(OLD_PREFS, Context.MODE_PRIVATE);
        if (value.isEmpty()) {
            secure.edit().remove(KEY).commit();
            old.edit().remove(OLD_KEY).commit();
            return;
        }
        try {
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            // 不要传调用方 IV：Android Keystore 默认 setRandomizedEncryptionRequired，
            // 会抛 "Caller-provided IV not permitted"。让 Keystore 自己生成并取回 IV。
            cipher.init(Cipher.ENCRYPT_MODE, key());
            byte[] iv = cipher.getIV();
            byte[] enc = cipher.doFinal(value.getBytes(StandardCharsets.UTF_8));
            String packed = Base64.encodeToString(iv, Base64.NO_WRAP) + ":"
                    + Base64.encodeToString(enc, Base64.NO_WRAP);
            // commit 而不是 apply：迁移时进程被杀不能只完成“删旧”没完成“写新”。
            if (!secure.edit().putString(KEY, packed).commit()) {
                throw new IllegalStateException("写入 Keystore 密文失败");
            }
            old.edit().remove(OLD_KEY).commit();
        } catch (Exception e) {
            // 加密失败不覆盖旧 token（如果有）；旧版本迁移失败时还能重试。
            // 但新密文不能留下半截。
            // 保留旧密文：加密失败不等于旧 token 失效，不能把还能用的钥匙删掉。
            android.util.Log.e("LAserToken", "Keystore 加密失败，保留旧配对码", e);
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
                android.util.Log.e("LAserToken", "Keystore 解密失败，按未配对处理", e);
                secure.edit().remove(KEY).commit();
                resetKey();
            }
        }
        // 旧版本迁移：读到明文 token 后立刻加密，随后删掉旧键。
        SharedPreferences old = app.getSharedPreferences(OLD_PREFS, Context.MODE_PRIVATE);
        String legacy = old.getString(OLD_KEY, "");
        if (legacy != null && !legacy.isEmpty()) {
            save(app, legacy);       // 会清掉 old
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
