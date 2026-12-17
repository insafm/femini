import cv2
import urllib.request
import urllib.error
import numpy as np
from typing import Optional, Union
from pathlib import Path
from gemini_watermark_remover.watermark_remover import WatermarkRemover, WatermarkSize

class FeminiWatermarkRemover(WatermarkRemover):
    """
    Custom wrapper that overrides the watermark size detection logic.
    Gemini uses total area rather than independent width/height thresholds.
    This also adds support for fallback positions and sizes if the standard
    detection fails (e.g. 9:16 aspect ratios using SMALL size at 96px margin).
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_margin: Optional[int] = None

    @staticmethod
    def get_watermark_size(image_width: int, image_height: int) -> WatermarkSize:
        # Gemini uses LARGE if the longest edge is > 1024
        if max(image_width, image_height) > 1024:
            return WatermarkSize.LARGE
        return WatermarkSize.SMALL

    def get_watermark_position(self, image_width: int, image_height: int,
                               size: WatermarkSize) -> tuple[int, int]:
        w, h, standard_margin = size.value
        margin = self.current_margin if self.current_margin is not None else standard_margin
        x = image_width - w - margin
        y = image_height - h - margin
        return (x, y)

    def get_correlation_score(self, image: np.ndarray, size: WatermarkSize, margin: int) -> float:
        height, width = image.shape[:2]
        w, h, _ = size.value
        x = width - w - margin
        y = height - h - margin
        if x < 0 or y < 0:
            return -1.0
            
        roi = image[y:y+h, x:x+w]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
        
        if size == WatermarkSize.SMALL and getattr(self, 'alpha_map_small', None) is not None:
            alpha_map = self.alpha_map_small
        elif size == WatermarkSize.LARGE and getattr(self, 'alpha_map_large', None) is not None:
            alpha_map = self.alpha_map_large
        else:
            alpha_map = self.create_default_alpha_map(size)
            
        alpha_normalized = (alpha_map * 255).astype(np.float32)
        try:
            corr = np.corrcoef(gray.flatten(), alpha_normalized.flatten())[0, 1]
            return float(corr) if not np.isnan(corr) else -1.0
        except Exception:
            return -1.0

    def remove_watermark_from_region(self, image_region: np.ndarray, alpha_map: np.ndarray) -> np.ndarray:
        """
        Apply reverse alpha blending with automatic alpha-scale estimation
        so both standard and lower-opacity watermarks are cleanly subtracted
        without inpainting blur.
        """
        alpha = alpha_map.astype(np.float32)
        if alpha.shape[:2] != image_region.shape[:2]:
            alpha = cv2.resize(
                alpha,
                (image_region.shape[1], image_region.shape[0]),
                interpolation=cv2.INTER_LINEAR,
            )

        region_f = image_region.astype(np.float32)

        def tv_l1(k: float) -> float:
            a = np.clip(alpha * k, 0.0, self.max_alpha)[:, :, None]
            restored = (region_f - a * self.logo_value) / (1.0 - a)
            gray = 0.114 * restored[:, :, 0] + 0.587 * restored[:, :, 1] + 0.299 * restored[:, :, 2]
            return float(np.abs(np.diff(gray, axis=0)).sum() + np.abs(np.diff(gray, axis=1)).sum())

        coarse = np.linspace(0.3, 1.2, 19)
        k_best = float(min(coarse, key=tv_l1))
        fine = np.linspace(max(0.3, k_best - 0.05), min(1.2, k_best + 0.05), 11)
        k_best = float(min(fine, key=tv_l1))
        alpha = np.clip(alpha * k_best, 0.0, self.max_alpha)

        return super().remove_watermark_from_region(image_region, alpha)

    def _load_v2_mask(self) -> Optional[np.ndarray]:
        if hasattr(self, '_v2_mask'):
            return self._v2_mask
        
        mask_path = Path(__file__).parent / 'gemini_watermark_v2_24px.png'
        if mask_path.exists():
            mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)
            if mask is not None:
                self._v2_mask = (mask.astype(np.float32) / 255.0)
                return self._v2_mask
        return None

    def _load_calibrated_v2_masks(self) -> dict[int, np.ndarray]:
        masks = {}
        for scale, filename in (
            (2, "gemini_watermark_v2_calibrated_48px.png"),
            (4, "gemini_watermark_v2_calibrated_96px.png"),
        ):
            path = Path(__file__).parent / filename
            mask = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if mask is not None:
                masks[scale] = mask.astype(np.float32) / 255.0
        return masks

    def _remove_calibrated_watermark(
        self,
        image: np.ndarray,
        mask: np.ndarray,
        x: int,
        y: int,
    ) -> np.ndarray:
        """Remove a calibrated mark with a padded footprint to clear antialiasing."""
        size = mask.shape[0]
        padding = max(2, round(size / 8))
        footprint_size = size + 2 * padding
        footprint = cv2.resize(
            mask,
            (footprint_size, footprint_size),
            interpolation=cv2.INTER_LINEAR,
        )
        footprint = (footprint > 0.004).astype(np.uint8) * 255
        footprint = cv2.dilate(footprint, np.ones((3, 3), np.uint8), iterations=1)
        full_mask = np.zeros(image.shape[:2], np.uint8)
        left = max(0, x - padding)
        top = max(0, y - padding)
        right = min(image.shape[1], left + footprint_size)
        bottom = min(image.shape[0], top + footprint_size)
        full_mask[top:bottom, left:right] = footprint[:bottom-top, :right-left]
        return cv2.inpaint(image, full_mask, 5, cv2.INPAINT_TELEA)

    def remove_watermark(self, image: np.ndarray,
                        force_size: Optional[WatermarkSize] = None,
                        force_margin: Optional[int] = None,
                        alpha_map: Optional[np.ndarray] = None,
                        auto_detect: bool = True) -> np.ndarray:
        if force_size and force_margin is not None:
            self.current_margin = force_margin
            return super().remove_watermark(image, force_size=force_size, alpha_map=alpha_map, auto_detect=False)

        if not auto_detect:
            return super().remove_watermark(image, force_size=force_size, alpha_map=alpha_map, auto_detect=False)

        height, width = image.shape[:2]

        # Calibration images with a black background need deterministic
        # restoration. Correlation is undefined on black pixels and can select
        # an arbitrary location with a perfect-looking score.
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        lower_right = gray[int(height * 0.50):, int(width * 0.50):]
        if float(np.median(gray)) <= 2.0 and float(lower_right.mean()) <= 8.0:
            bright = (gray > 10).astype(np.uint8)
            bright[:int(height * 0.50), :] = 0
            bright[:, :int(width * 0.50)] = 0
            components, _, stats, _ = cv2.connectedComponentsWithStats(bright, 8)
            candidates = []
            for component in range(1, components):
                x, y, w, h, area = stats[component]
                if area < 100 or w < 20 or h < 20 or w > 140 or h > 140:
                    continue
                candidates.append((area, x, y, w, h))

            if candidates:
                _, x, y, w, h = max(candidates)
                footprint = max(w, h)
                if footprint <= 52:
                    footprint = 48
                elif footprint <= 108:
                    footprint = 96
                center_x = x + w / 2.0
                center_y = y + h / 2.0
                left = max(0, int(round(center_x - footprint / 2.0)))
                top = max(0, int(round(center_y - footprint / 2.0)))
                result = image.copy()
                result[top:top+footprint, left:left+footprint] = 0
                print(
                    f"Black calibration watermark removed at "
                    f"({left}, {top}) size={footprint}"
                )
                return result
        
        # We will collect all matches here to find the absolute best if strict detection fails
        all_configs = []
        valid_configs = []

        def get_laplacian_corr(roi_img, mask_img):
            gray = cv2.cvtColor(roi_img, cv2.COLOR_BGR2GRAY).astype(np.float32)
            lap_img = cv2.Laplacian(gray, cv2.CV_32F)
            lap_mask = cv2.Laplacian(mask_img.astype(np.float32), cv2.CV_32F)
            return np.corrcoef(lap_img.flatten(), lap_mask.flatten())[0, 1]

        # --- NEW V2 WATERMARK CHECK ---
        v2_mask = self._load_v2_mask()
        calibrated_v2_masks = self._load_calibrated_v2_masks()
        v2_w, v2_h = 24, 24
        scaled_v2_configs = []
        free_scaled_v2_configs = []
        calibrated_configs = []
        free_calibrated_configs = []
        if v2_mask is not None:
            # Check margins 48 and 49
            for test_margin in [48, 49]:
                x = width - v2_w - test_margin
                y = height - v2_h - test_margin
                if x >= 0 and y >= 0:
                    roi = image[y:y+v2_h, x:x+v2_w]
                    try:
                        corr = get_laplacian_corr(roi, v2_mask)
                        if not np.isnan(corr):
                            all_configs.append((corr, 'V2', test_margin, x, y))
                            if corr > 0.40:
                                valid_configs.append((corr, 'V2', test_margin, x, y))
                    except Exception:
                        pass

            # High-resolution Gemini downloads can scale the V2 star by 2x-4x
            # and keep the proportional 48px edge margin.
            gray_image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY).astype(np.float32)
            image_highpass = gray_image - cv2.GaussianBlur(gray_image, (0, 0), 3)
            for scale in (2, 3, 4):
                scaled_mask = cv2.resize(
                    v2_mask * 255.0,
                    (v2_w * scale, v2_h * scale),
                    interpolation=cv2.INTER_LINEAR,
                ).astype(np.float32)
                mask_highpass = scaled_mask - cv2.GaussianBlur(scaled_mask, (0, 0), 3)
                margin = 48 * scale
                x = width - scaled_mask.shape[1] - margin
                y = height - scaled_mask.shape[0] - margin
                if x < 0 or y < 0:
                    continue
                roi = image_highpass[y:y+scaled_mask.shape[0], x:x+scaled_mask.shape[1]]
                score = cv2.matchTemplate(roi, mask_highpass, cv2.TM_CCOEFF_NORMED)[0, 0]
                if np.isfinite(score):
                    scaled_v2_configs.append((float(score), scaled_mask / 255.0, x, y, scale))

            # Some normal-resolution Gemini downloads place the V2 mark above
            # the bottom edge. Search the lower image area instead of assuming
            # a fixed margin, while excluding unrelated upper-scene matches.
            search_top = int(height * 0.60)
            for scale in (1, 2, 3, 4):
                scaled_mask = cv2.resize(
                    v2_mask * 255.0,
                    (v2_w * scale, v2_h * scale),
                    interpolation=cv2.INTER_LINEAR,
                ).astype(np.float32)
                mask_highpass = scaled_mask - cv2.GaussianBlur(scaled_mask, (0, 0), 3)
                search_region = image_highpass[search_top:, :]
                match = cv2.matchTemplate(search_region, mask_highpass, cv2.TM_CCOEFF_NORMED)
                _, score, _, location = cv2.minMaxLoc(match)
                if np.isfinite(score):
                    free_scaled_v2_configs.append((
                        float(score),
                        scaled_mask / 255.0,
                        location[0],
                        location[1] + search_top,
                        scale,
                    ))

            # Prefer masks sampled from current Gemini black-background
            # calibrations when searching normal images at arbitrary positions.
            for scale, calibrated_mask in calibrated_v2_masks.items():
                mask_pixels = calibrated_mask * 255.0
                mask_highpass = mask_pixels - cv2.GaussianBlur(mask_pixels, (0, 0), 3)
                search_region = image_highpass[search_top:, :]
                match = cv2.matchTemplate(search_region, mask_highpass, cv2.TM_CCOEFF_NORMED)
                _, score, _, location = cv2.minMaxLoc(match)
                if np.isfinite(score):
                    free_calibrated_configs.append((
                        float(score),
                        calibrated_mask,
                        location[0],
                        location[1] + search_top,
                        scale,
                    ))

                # Also test the calibrated proportional position used by the
                # black calibration images. This is reliable for large outputs
                # where scene texture can beat the watermark in a free search.
                margin = 48 * scale
                x = width - calibrated_mask.shape[1] - margin
                y = height - calibrated_mask.shape[0] - margin
                if x >= 0 and y >= 0:
                    roi = image_highpass[y:y+calibrated_mask.shape[0], x:x+calibrated_mask.shape[1]]
                    score = cv2.matchTemplate(roi, mask_highpass, cv2.TM_CCOEFF_NORMED)[0, 0]
                    if np.isfinite(score):
                        calibrated_configs.append((float(score), calibrated_mask, x, y, scale))

                    # The calibrated mask preserves the watermark's absolute
                    # intensity, so also score the original pixels at the
                    # known proportional location. This is more reliable than
                    # high-pass matching when the watermark sits on dark cloth.
                    raw_roi = cv2.cvtColor(
                        image[y:y+calibrated_mask.shape[0], x:x+calibrated_mask.shape[1]],
                        cv2.COLOR_BGR2GRAY,
                    ).astype(np.float32)
                    raw_score = cv2.matchTemplate(
                        raw_roi,
                        (calibrated_mask * 255.0).astype(np.float32),
                        cv2.TM_CCOEFF_NORMED,
                    )[0, 0]
                    if np.isfinite(raw_score):
                        calibrated_configs.append((float(raw_score), calibrated_mask, x, y, scale))

        # Gemini's high-resolution download is commonly 2x the manual download.
        # In that case the legacy 48px watermark and its margin are scaled too.
        scaled_configs = []
        for scale in (2, 3):
            scaled_w = 48 * scale
            scaled_h = 48 * scale
            scaled_alpha = cv2.resize(
                self.alpha_map_small,
                (scaled_w, scaled_h),
                interpolation=cv2.INTER_LINEAR,
            )
            for base_margin in (32, 64, 96):
                scaled_margin = base_margin * scale
                x = width - scaled_w - scaled_margin
                y = height - scaled_h - scaled_margin
                if x < 0 or y < 0:
                    continue
                roi = image[y:y+scaled_h, x:x+scaled_w]
                try:
                    corr = get_laplacian_corr(roi, scaled_alpha * 255.0)
                    if not np.isnan(corr):
                        scaled_configs.append((corr, scaled_alpha, scaled_margin, x, y))
                except Exception:
                    pass

        # --- OLD WATERMARK CHECK FALLBACK ---
        configs_to_try = []
        default_size = self.get_watermark_size(width, height)
        
        if force_size:
            configs_to_try.extend([
                (force_size, None), (force_size, 64), (force_size, 80), (force_size, 96),
            ])
        else:
            other_size = WatermarkSize.SMALL if default_size == WatermarkSize.LARGE else WatermarkSize.LARGE
            configs_to_try.extend([
                (default_size, None), (default_size, 64), (default_size, 80), (default_size, 96),
                (other_size, None), (other_size, 64), (other_size, 80), (other_size, 96)
            ])

        for test_size, test_margin in configs_to_try:
            actual_margin = test_margin if test_margin is not None else test_size.value[2]
            sw, sh, _ = test_size.value
            x = width - sw - actual_margin
            y = height - sh - actual_margin
            
            if x >= 0 and y >= 0:
                roi = image[y:y+sh, x:x+sw]
                alpha_map = self.alpha_map_small if test_size == WatermarkSize.SMALL else self.alpha_map_large
                alpha_norm = alpha_map * 255.0
                
                try:
                    corr = get_laplacian_corr(roi, alpha_norm)
                    if not np.isnan(corr):
                        all_configs.append((corr, test_size, actual_margin, None, None))
                        if corr > 0.40:
                            valid_configs.append((corr, test_size, actual_margin, None, None))
                except Exception:
                    pass

        # Helper function to apply a configuration
        def apply_config(best_corr, best_size, best_margin, bx, by, is_fallback=False):
            if isinstance(best_size, np.ndarray):
                print(
                    f"Legacy Watermark detected: Applying scaled SMALL, "
                    f"margin={best_margin} (correlation: {best_corr:.2f})"
                )
                roi = image[by:by+best_size.shape[0], bx:bx+best_size.shape[1]]
                restored = self.remove_watermark_from_region(roi, best_size)
                result = image.copy()
                result[by:by+best_size.shape[0], bx:bx+best_size.shape[1]] = restored
                return result
            if best_size == 'V2':
                prefix = "Standard detection failed." if is_fallback else "New V2 Watermark detected"
                print(f"{prefix} Applying V2 at ({bx}, {by}) [margin {best_margin}] (correlation: {best_corr:.2f})")
                roi = image[by:by+v2_h, bx:bx+v2_w]
                alpha_3ch = np.stack([v2_mask]*3, axis=-1)
                restored = (roi.astype(np.float32) - 255.0 * alpha_3ch) / np.clip(1.0 - alpha_3ch, 0.001, 1.0)
                result = image.copy()
                result[by:by+v2_h, bx:bx+v2_w] = np.clip(restored, 0, 255).astype(np.uint8)
                return result
            else:
                self.current_margin = best_margin
                prefix = "Standard detection failed." if is_fallback else "Legacy Watermark detected:"
                print(f"{prefix} Applying legacy size={best_size.name}, margin={best_margin} (correlation: {best_corr:.2f})")
                return super(FeminiWatermarkRemover, self).remove_watermark(image, force_size=best_size, alpha_map=alpha_map, auto_detect=False)

        if calibrated_configs:
            best_score, best_mask, best_x, best_y, best_scale = max(
                calibrated_configs, key=lambda config: config[0]
            )
            if best_score >= 0.40:
                print(
                    f"Calibrated V2 Watermark detected: applying scale={best_scale} "
                    f"at ({best_x}, {best_y}) (correlation: {best_score:.2f})"
                )
                return self._remove_calibrated_watermark(
                    image, best_mask, best_x, best_y
                )

        if scaled_v2_configs:
            best_score, best_mask, best_x, best_y, best_scale = max(
                scaled_v2_configs, key=lambda config: config[0]
            )
            if best_score >= 0.40:
                print(
                    f"Scaled V2 Watermark detected: applying scale={best_scale} "
                    f"at ({best_x}, {best_y}) (correlation: {best_score:.2f})"
                )
                roi = image[best_y:best_y+best_mask.shape[0], best_x:best_x+best_mask.shape[1]]
                mask_3ch = np.stack([best_mask] * 3, axis=-1)
                restored = (roi.astype(np.float32) - 255.0 * mask_3ch) / np.clip(
                    1.0 - mask_3ch, 0.001, 1.0
                )
                result = image.copy()
                result[best_y:best_y+best_mask.shape[0], best_x:best_x+best_mask.shape[1]] = np.clip(
                    restored, 0, 255
                ).astype(np.uint8)
                return result

        # 1. Prefer a confident match at the actual downloaded scale.
        confident_scaled = [config for config in scaled_configs if config[0] > 0.40]
        if confident_scaled:
            return apply_config(*max(confident_scaled, key=lambda x: x[0]))

        # 2. Try to apply a confident standard configuration
        if valid_configs:
            valid_configs.sort(reverse=True, key=lambda x: x[0])
            return apply_config(*valid_configs[0], is_fallback=False)

        # 3. Arbitrary-position matches need a stronger score than the
        # proportional-position checks to avoid mistaking scene texture
        # for the watermark.
        if free_calibrated_configs:
            best_score, best_mask, best_x, best_y, best_scale = max(
                free_calibrated_configs, key=lambda config: config[0]
            )
            if best_score >= 0.60:
                print(
                    f"Calibrated V2 Watermark detected: applying scale={best_scale} "
                    f"at ({best_x}, {best_y}) (correlation: {best_score:.2f})"
                )
                return self._remove_calibrated_watermark(
                    image, best_mask, best_x, best_y
                )

        if free_scaled_v2_configs:
            best_score, best_mask, best_x, best_y, best_scale = max(
                free_scaled_v2_configs, key=lambda config: config[0]
            )
            if best_score >= 0.60:
                print(
                    f"Scaled V2 Watermark detected: applying scale={best_scale} "
                    f"at ({best_x}, {best_y}) (correlation: {best_score:.2f})"
                )
                roi = image[best_y:best_y+best_mask.shape[0], best_x:best_x+best_mask.shape[1]]
                mask_3ch = np.stack([best_mask] * 3, axis=-1)
                restored = (roi.astype(np.float32) - 255.0 * mask_3ch) / np.clip(
                    1.0 - mask_3ch, 0.001, 1.0
                )
                result = image.copy()
                result[best_y:best_y+best_mask.shape[0], best_x:best_x+best_mask.shape[1]] = np.clip(
                    restored, 0, 255
                ).astype(np.uint8)
                return result
            
        # 3. Do not edit unrelated pixels when no confident watermark match exists.
        if all_configs:
            all_configs.sort(reverse=True, key=lambda x: x[0])
            best_config = all_configs[0]
            if best_config[0] >= 0.40:
                return apply_config(*best_config, is_fallback=True)

        print("No confident watermark detected; leaving image unchanged")
        return image

def is_url(path: str) -> bool:
    """Check if the path is a URL."""
    return str(path).startswith(('http://', 'https://'))

def load_image_from_url(url: str) -> Optional[np.ndarray]:
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        })
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = np.frombuffer(resp.read(), np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
            return image
    except Exception as e:
        print(f"Error: Failed to load image from URL: {e}")
        return None

def process_image_custom(input_path: Union[str, Path],
                         output_path: Union[str, Path],
                         remove: bool = True,
                         force_size: Optional[WatermarkSize] = None,
                         force_margin: Optional[int] = None,
                         logo_value: float = 255.0,
                         auto_detect: bool = True) -> bool:
    """
    Custom wrapper for processing images using FeminiWatermarkRemover.
    """
    try:
        input_str = str(input_path)
        output_path = Path(output_path)

        if is_url(input_str):
            image = load_image_from_url(input_str)
            if image is None:
                return False
        else:
            input_path = Path(input_str)
            image = cv2.imread(str(input_path), cv2.IMREAD_COLOR)
            if image is None:
                print(f"Error: Failed to load image: {input_path}")
                return False

        # Use our custom remover
        engine = FeminiWatermarkRemover(logo_value=logo_value)

        if remove:
            result = engine.remove_watermark(image, force_size=force_size, force_margin=force_margin, auto_detect=auto_detect)
        else:
            result = engine.add_watermark(image, force_size=force_size)

        output_path.parent.mkdir(parents=True, exist_ok=True)

        ext = output_path.suffix.lower()
        if ext in ['.jpg', '.jpeg']:
            success = cv2.imwrite(str(output_path), result, [cv2.IMWRITE_JPEG_QUALITY, 100])
        elif ext == '.png':
            success = cv2.imwrite(str(output_path), result, [cv2.IMWRITE_PNG_COMPRESSION, 6])
        elif ext == '.webp':
            success = cv2.imwrite(str(output_path), result, [cv2.IMWRITE_WEBP_QUALITY, 101])
        else:
            success = cv2.imwrite(str(output_path), result)

        if not success:
            print(f"Error: Failed to write image: {output_path}")
            return False

        return True

    except Exception as e:
        print(f"Error processing {input_path}: {e}")
        return False
