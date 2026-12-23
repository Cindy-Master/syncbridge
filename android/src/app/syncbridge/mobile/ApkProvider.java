package app.syncbridge.mobile;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;

import java.io.File;
import java.io.FileNotFoundException;

/** 只把下载好的新版安装包借给系统安装器读一下；不导出，只有带了临时读权限的安装器能打开，别的路径一律没有。 */
public class ApkProvider extends ContentProvider {
    static final String NAME = "tongqiao-update.apk";

    static Uri uri(Context c) {
        return Uri.parse("content://" + c.getPackageName() + ".apk/" + NAME);
    }

    static File file(Context c) {
        return new File(new File(c.getCacheDir(), "update"), NAME);
    }

    @Override
    public boolean onCreate() {
        return true;
    }

    private File pick(Uri uri) throws FileNotFoundException {
        if (!NAME.equals(uri.getLastPathSegment()) || uri.getPathSegments().size() != 1) throw new FileNotFoundException();
        File f = file(getContext());
        if (!f.isFile()) throw new FileNotFoundException();
        return f;
    }

    @Override
    public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        if (!"r".equals(mode)) throw new SecurityException("只能读");
        return ParcelFileDescriptor.open(pick(uri), ParcelFileDescriptor.MODE_READ_ONLY);
    }

    @Override
    public Cursor query(Uri uri, String[] projection, String selection, String[] args, String order) {
        // 有的安装器先问文件名和大小
        try {
            File f = pick(uri);
            MatrixCursor out = new MatrixCursor(new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE});
            out.addRow(new Object[]{NAME, f.length()});
            return out;
        } catch (FileNotFoundException e) {
            return null;
        }
    }

    @Override
    public String getType(Uri uri) {
        return "application/vnd.android.package-archive";
    }

    @Override
    public Uri insert(Uri uri, ContentValues values) {
        throw new UnsupportedOperationException();
    }

    @Override
    public int delete(Uri uri, String selection, String[] args) {
        throw new UnsupportedOperationException();
    }

    @Override
    public int update(Uri uri, ContentValues values, String selection, String[] args) {
        throw new UnsupportedOperationException();
    }
}
