import fs from 'node:fs';
import path from 'node:path';

/** 在同步块内选择不存在的目标文件名，调用方紧接着 rename 可避免并发覆盖。 */
export function chooseUniqueDest(outputDir, base, ext) {
  let dest = path.join(outputDir, `${base}${ext}`);
  let n = 1;
  while (fs.existsSync(dest)) {
    dest = path.join(outputDir, `${base} (${n})${ext}`);
    n += 1;
  }
  const resolved = path.resolve(dest);
  if (!resolved.startsWith(path.resolve(outputDir) + path.sep)) {
    throw new Error('非法输出路径');
  }
  return resolved;
}
