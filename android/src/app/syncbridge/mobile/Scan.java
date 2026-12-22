package app.syncbridge.mobile;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.ReaderException;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;

import java.util.Collections;
import java.util.EnumMap;
import java.util.Map;

/** 从相机的一帧画面里认二维码。只用到亮度那一层，所以不管相机给的是哪种 YUV 排法。 */
final class Scan {
    private static final Map<DecodeHintType, Object> HINTS = new EnumMap<>(DecodeHintType.class);

    static {
        HINTS.put(DecodeHintType.POSSIBLE_FORMATS, Collections.singletonList(BarcodeFormat.QR_CODE));
        HINTS.put(DecodeHintType.TRY_HARDER, Boolean.TRUE);
    }

    private Scan() {
    }

    static String decode(byte[] luminance, int width, int height) {
        if (luminance.length < width * height) return null;
        // 只看中间的正方形：手机竖着拿时画面是横的，两边没用
        int side = Math.min(width, height), left = (width - side) / 2, top = (height - side) / 2;
        PlanarYUVLuminanceSource source = new PlanarYUVLuminanceSource(luminance, width, height, left, top, side, side, false);
        try {
            return new QRCodeReader().decode(new BinaryBitmap(new HybridBinarizer(source)), HINTS).getText();
        } catch (ReaderException | RuntimeException e) {
            return null;
        }
    }
}
