"""Software VIC-II framebuffer for local preview + recording.

Shadows the C64 memory ranges the render path writes (screen RAM, color RAM,
bitmap area, VIC registers) by subscribing to backend write events, then
renders the current state to a 320×200 BGR image on demand. Covers the four
modes c64cast renders to: standard text, MCM, hires and mhires.

See docs/architecture/video-color.md#framebufferpy--previewpy--the-software-mirror-behind-preview-and-recording.
"""

from __future__ import annotations

import threading

import numpy as np

from c64cast.hw.c64 import REU, SCREEN, VECTORS, VIC, VIC_BANK_0, VIC_BANK_2

from .flicker import fuse_indices
from .modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    DD00_BANK_2,
    DMCM_HOSTDMA_SWAP_IRQ_HANDLER,
    DMCM_HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
    DMCM_HOSTDMA_TRACKER_OFF_BG1,
    DMCM_HOSTDMA_TRACKER_OFF_BG2,
    FLICKER_SWAP_IRQ_HANDLER,
    FLICKER_SWAP_REPORTING_IRQ_HANDLER,
    FLICKER_TRACKER_OFF_BANK,
    FLICKER_TRACKER_OFF_D018,
    FRAME_TRACKER_ADDR,
    FRAME_TRACKER_LEN,
    HOSTDMA_SWAP_IRQ_HANDLER,
    HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
    HOSTDMA_TRACKER_OFF_BANK,
    HOSTDMA_TRACKER_OFF_BG0,
    MHIRES_FRAME_TRACKER_LEN,
    REU_VIDEO_SCREEN_BASE,
    REU_VIDEO_TOP,
    SwapFlavor,
    bank_swap_flavors,
)
from .palette import C64_PALETTE_BGR

_DMCM_HANDLERS = (DMCM_HOSTDMA_SWAP_IRQ_HANDLER, DMCM_HOSTDMA_SWAP_REPORTING_IRQ_HANDLER)
_HOSTDMA_HANDLERS = (
    HOSTDMA_SWAP_IRQ_HANDLER,
    HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
    *_DMCM_HANDLERS,
)
_FLICKER_HANDLERS = (FLICKER_SWAP_IRQ_HANDLER, FLICKER_SWAP_REPORTING_IRQ_HANDLER)
_REC_REGS_LEN = REU.LENGTH_HI + 1 - REU.C64_ADDR_LO


def _installed_is_one_of(ram: bytes, handlers: tuple[bytes, ...]) -> bool:
    at = BANK_SWAP_IRQ_HANDLER_ADDR
    return any(ram[at : at + len(handler)] == handler for handler in handlers)


def _swap_handler_is_hooked(ram: bytes | bytearray) -> bool:
    return ram[VECTORS.IRQ] | (ram[VECTORS.IRQ + 1] << 8) == BANK_SWAP_IRQ_HANDLER_ADDR


def _reu_swap_flavor(ram: bytes | bytearray) -> SwapFlavor | None:
    """Which REU bank-swap dispatcher is running, or None. Teardown unhooks
    $0314 and leaves the handler's bytes behind, so both are checked."""
    if not _swap_handler_is_hooked(ram):
        return None
    at = BANK_SWAP_IRQ_HANDLER_ADDR
    for handler, flavor in bank_swap_flavors().items():
        if ram[at : at + len(handler)] == handler:
            return flavor
    return None


def _builtin_charset() -> bytes:
    """Render an 8×8 ASCII-only charset using cv2.putText for the visible
    glyphs (screen codes 0x20-0x5F → ASCII space..underscore). Returns a
    2048-byte block in C64 charset layout (each char = 8 bytes, one row
    per byte, MSB = leftmost pixel)."""
    import cv2

    cs = bytearray(2048)
    for code in range(0x20, 0x60):
        ch = chr(code)
        img = np.zeros((8, 8), dtype=np.uint8)
        cv2.putText(img, ch, (0, 7), cv2.FONT_HERSHEY_PLAIN, 0.5, 255, 1, cv2.LINE_8)
        bits = (img > 128).astype(np.uint8)
        for row in range(8):
            byte = 0
            for col in range(8):
                byte |= int(bits[row, col]) << (7 - col)
            cs[code * 8 + row] = byte
    # Screen codes, not PETSCII: the default charset has @ at 0, A at 1, Z at 26.
    for code in range(0x01, 0x1B):
        ascii_code = 0x40 + code  # A..Z
        ch = chr(ascii_code)
        img = np.zeros((8, 8), dtype=np.uint8)
        cv2.putText(img, ch, (0, 7), cv2.FONT_HERSHEY_PLAIN, 0.5, 255, 1, cv2.LINE_8)
        bits = (img > 128).astype(np.uint8)
        for row in range(8):
            byte = 0
            for col in range(8):
                byte |= int(bits[row, col]) << (7 - col)
            cs[code * 8 + row] = byte
    cs[0x60 * 8 : 0x60 * 8 + 8] = bytes([0xFF] * 8)
    # Screen codes $80-$FF are the real ROM's reverse-video twins of $00-$7F.
    for i in range(1024):
        cs[1024 + i] = ~cs[i] & 0xFF
    return bytes(cs)


class Framebuffer:
    """Shadow + renderer. Register with `api.add_write_listener(fb.on_write)`
    and `api.add_reu_write_listener(fb.on_reu_write)`."""

    def __init__(self, charset_path: str | None = None):
        self.ram = bytearray(0x10000)
        # Post-reset VIC and color-RAM state, so the mirror agrees with the C64
        # about the screen nothing has written to yet.
        self.ram[VIC.D011_CONTROL_1] = 0x1B
        self.ram[VIC.D016_CONTROL_2] = 0x08
        self.ram[VIC.D018_MEMORY] = 0x14
        self.ram[VIC.D020_BORDER] = 14  # light blue
        self.ram[VIC.D021_BG0] = 6  # blue
        for i in range(SCREEN.N_CELLS):
            self.ram[SCREEN.COLOR_RAM + i] = 14
        self._staged = bytearray(REU_VIDEO_TOP - REU_VIDEO_SCREEN_BASE)
        self._lock = threading.Lock()

        from c64cast.hw.char_rom import load_glyphs

        self.charset = load_glyphs(charset_path)

    def on_write(self, address: int, data: bytes):
        """Shadow a memory write. Safe to call from the API's writer thread."""
        if not data:
            return
        end = address + len(data)
        if end > 0x10000:
            data = data[: 0x10000 - address]
            end = 0x10000
        with self._lock:
            self.ram[address:end] = data
            if address <= REU.COMMAND < end and self.ram[REU.COMMAND] == REU.CMD_FETCH_EXEC:
                self._fetch(bytes(self.ram[REU.C64_ADDR_LO : REU.LENGTH_HI + 1]))
            if address <= FRAME_TRACKER_ADDR < end:
                self._follow_staged_frame()

    def on_reu_write(self, reu_offset: int, data: bytes) -> None:
        """Shadow a REU write to the video staging area. Audio streams through
        the rest of the REU."""
        start = max(reu_offset, REU_VIDEO_SCREEN_BASE)
        end = min(reu_offset + len(data), REU_VIDEO_TOP)
        if start >= end:
            return
        with self._lock:
            self._staged[start - REU_VIDEO_SCREEN_BASE : end - REU_VIDEO_SCREEN_BASE] = data[
                start - reu_offset : end - reu_offset
            ]

    def _fetch(self, regs: bytes) -> None:
        """The REU's copy into C64 memory for one set of $DF02-$DF08 bytes."""
        dest = int.from_bytes(regs[0:2], "little")
        length = int.from_bytes(regs[5:7], "little")
        start = int.from_bytes(regs[2:5], "little") - REU_VIDEO_SCREEN_BASE
        if start >= 0 and start + length <= len(self._staged):
            self.ram[dest : dest + length] = self._staged[start : start + length]

    def _follow_staged_frame(self) -> None:
        """Do what the C64's bank-swap IRQ does with a frame the host has just
        armed, except that the frame always goes to bank 0: which bank is on
        show is the IRQ's business and never crosses the wire."""
        flavor = _reu_swap_flavor(self.ram)
        if flavor is None:
            return
        length = MHIRES_FRAME_TRACKER_LEN if flavor.mhires else FRAME_TRACKER_LEN
        tracker = bytes(self.ram[FRAME_TRACKER_ADDR : FRAME_TRACKER_ADDR + length])
        if not tracker[-1]:
            return
        bitmap, screen, color = (
            tracker[i * _REC_REGS_LEN : (i + 1) * _REC_REGS_LEN] for i in range(3)
        )
        self._fetch(bitmap)
        self._fetch(screen)
        if flavor.mhires:
            self._fetch(color)
            bg0, bg1_bg2 = tracker[-3:-1]
            self.ram[VIC.D021_BG0] = bg0
            self.ram[VIC.D022_BG1] = bg1_bg2 & 0x0F
            self.ram[VIC.D023_BG2] = bg1_bg2 >> 4

    def render(self) -> np.ndarray:
        """Produce a (200, 320, 3) uint8 BGR image of the current screen."""
        with self._lock:
            ram = bytes(self.ram)  # snapshot
        d011 = ram[VIC.D011_CONTROL_1]
        d016 = ram[VIC.D016_CONTROL_2]
        is_bitmap = bool(d011 & 0x20)
        is_multicolor = bool(d016 & 0x10)
        if is_bitmap and not is_multicolor:
            return self._render_hires(ram)
        if is_bitmap and is_multicolor:
            return self._render_mhires(ram)
        if is_multicolor:
            return self._render_mcm(ram)
        return self._render_text(ram)

    def _vic_bank_base(self, ram: bytes) -> int:
        """0x0000 or 0x8000: which VIC bank a bank-swapping bitmap mode's
        per-frame IRQ is most recently armed to swap to.

        The swap itself is a C64-side ``STA $DD00`` inside the raster IRQ, so
        the host never issues that write and the shadow's own $DD00 byte never
        moves — it would read forever whatever setup() last wrote there. What
        DOES cross the wire every push is the tracker's pending-bank byte,
        which is what the next safe vblank commits to $DD00; by the time
        anything calls render() the real swap has all but certainly already
        run (the raster gate defers it at most one field — see modes_irq.py),
        so the tracker is the best host-observable proxy for "current bank."

        Bank 0 whenever no host-DMA bank-swapping handler is installed: plain
        single-buffer, or a REU-staged mode (`_follow_staged_frame`)."""
        if not _swap_handler_is_hooked(ram):
            return VIC_BANK_0.BASE
        if _installed_is_one_of(ram, _HOSTDMA_HANDLERS):
            bank_byte = ram[FRAME_TRACKER_ADDR + HOSTDMA_TRACKER_OFF_BANK]
        elif _installed_is_one_of(ram, _FLICKER_HANDLERS):
            bank_byte = ram[FRAME_TRACKER_ADDR + FLICKER_TRACKER_OFF_BANK]
        else:
            return VIC_BANK_0.BASE
        return VIC_BANK_2.BASE if bank_byte == DD00_BANK_2 else VIC_BANK_0.BASE

    def _flicker_page_b(self, ram: bytes, bank_base: int) -> int | None:
        """Address of the second screen page when flicker blending is live, else
        None.

        Detected purely from the outbound write stream — the IRQ vector points
        at the swap handler AND the handler bytes at that address are the flicker
        flavor — so the mirror keeps reconstructing rather than being told
        anything out of band. Checking the vector matters: teardown unhooks
        $0314 but leaves both the handler and its tracker in RAM, so the page
        bytes alone would keep reporting a blend into the next scene."""
        vector = ram[VECTORS.IRQ] | (ram[VECTORS.IRQ + 1] << 8)
        if vector != BANK_SWAP_IRQ_HANDLER_ADDR:
            return None
        if not _installed_is_one_of(ram, _FLICKER_HANDLERS):
            return None
        page_b = ram[FRAME_TRACKER_ADDR + FLICKER_TRACKER_OFF_D018 + 1]
        # $D018's matrix nibble is bank-relative, hence the bank_base addend.
        return bank_base + ((page_b >> 4) & 0x0F) * 0x400

    def _render_hires(self, ram: bytes) -> np.ndarray:
        """320×200 hires bitmap. Each 8×8 cell has FG (high nibble of screen
        RAM byte) and BG (low nibble)."""
        bank_base = self._vic_bank_base(ram)
        bitmap_base = bank_base + SCREEN.BITMAP
        screen_base = bank_base + SCREEN.RAM
        bitmap = np.frombuffer(
            ram[bitmap_base : bitmap_base + SCREEN.BITMAP_BYTES],
            dtype=np.uint8,
        ).reshape(25, 40, 8)
        screen = np.frombuffer(
            ram[screen_base : screen_base + SCREEN.N_CELLS],
            dtype=np.uint8,
        ).reshape(25, 40)
        fg = (screen >> 4) & 0x0F
        bg = screen & 0x0F
        page_b = self._flicker_page_b(ram, bank_base)
        if page_b is None:
            fg_palette = C64_PALETTE_BGR[fg]
            bg_palette = C64_PALETTE_BGR[bg]
        else:
            # Both pages share the bitmap, so only the cell colors differ.
            screen_b = np.frombuffer(ram[page_b : page_b + SCREEN.N_CELLS], dtype=np.uint8).reshape(
                25, 40
            )
            fg_palette = fuse_indices(fg, (screen_b >> 4) & 0x0F)
            bg_palette = fuse_indices(bg, screen_b & 0x0F)
        img = np.empty((200, 320, 3), dtype=np.uint8)
        for cy in range(25):
            for cx in range(40):
                cell = bitmap[cy, cx]
                fg_col = fg_palette[cy, cx]
                bg_col = bg_palette[cy, cx]
                for row in range(8):
                    bits = cell[row]
                    for col in range(8):
                        on = (bits >> (7 - col)) & 1
                        img[cy * 8 + row, cx * 8 + col] = fg_col if on else bg_col
        return img

    def _render_mhires(self, ram: bytes) -> np.ndarray:
        """160×200 multicolor bitmap. 4 colors per cell: 00=$D021, 01=high
        nibble of screen RAM, 10=low nibble of screen RAM, 11=color RAM."""
        bank_base = self._vic_bank_base(ram)
        bitmap_base = bank_base + SCREEN.BITMAP
        screen_base = bank_base + SCREEN.RAM
        bitmap = np.frombuffer(
            ram[bitmap_base : bitmap_base + SCREEN.BITMAP_BYTES],
            dtype=np.uint8,
        ).reshape(25, 40, 8)
        screen = np.frombuffer(
            ram[screen_base : screen_base + SCREEN.N_CELLS],
            dtype=np.uint8,
        ).reshape(25, 40)
        # Color RAM ($D800) is never banked — one SRAM whatever the VIC bank is.
        color_ram = np.frombuffer(
            ram[SCREEN.COLOR_RAM : SCREEN.COLOR_RAM + SCREEN.N_CELLS],
            dtype=np.uint8,
        ).reshape(25, 40)
        bg0, _, _ = self._background_colors(ram)
        page_b = self._flicker_page_b(ram, bank_base)
        if page_b is None:
            c1_palette = C64_PALETTE_BGR[(screen >> 4) & 0x0F]
            c2_palette = C64_PALETTE_BGR[screen & 0x0F]
        else:
            # Only c1/c2 alternate: c3 is the un-banked $D800 and bg0 the single
            # $D021 register, so both fields read one value there.
            screen_b = np.frombuffer(ram[page_b : page_b + SCREEN.N_CELLS], dtype=np.uint8).reshape(
                25, 40
            )
            c1_palette = fuse_indices((screen >> 4) & 0x0F, (screen_b >> 4) & 0x0F)
            c2_palette = fuse_indices(screen & 0x0F, screen_b & 0x0F)
        img = np.empty((200, 320, 3), dtype=np.uint8)
        for cy in range(25):
            for cx in range(40):
                cell = bitmap[cy, cx]
                colors = [
                    C64_PALETTE_BGR[bg0],
                    c1_palette[cy, cx],
                    c2_palette[cy, cx],
                    C64_PALETTE_BGR[color_ram[cy, cx] & 0x0F],
                ]
                for row in range(8):
                    b = cell[row]
                    for col in range(4):
                        pair = (b >> (6 - col * 2)) & 0x03
                        c = colors[pair]
                        x = cx * 8 + col * 2
                        img[cy * 8 + row, x] = c
                        img[cy * 8 + row, x + 1] = c
        return img

    def _char_layout(self, ram: bytes) -> tuple[np.ndarray, bytes]:
        """The (25, 40) screen matrix and the 2 KB charset $D018 selects in
        the VIC bank on show."""
        d018 = ram[VIC.D018_MEMORY]
        bank_base = self._vic_bank_base(ram)
        screen_base = bank_base + ((d018 >> 4) & 0x0F) * 0x400
        charset_base = bank_base + ((d018 >> 1) & 0x07) * 0x800
        screen = np.frombuffer(
            ram[screen_base : screen_base + SCREEN.N_CELLS],
            dtype=np.uint8,
        ).reshape(25, 40)
        # The VIC sees the character ROM, not RAM, at $1000-$1FFF of both banks.
        if VIC_BANK_0.CHAR_ROM <= charset_base - bank_base < VIC_BANK_0.CHAR_ROM + 0x1000:
            return screen, self.charset
        return screen, ram[charset_base : charset_base + 0x800]

    def _render_text(self, ram: bytes) -> np.ndarray:
        """Standard 40×25 char mode. Each cell: screen code, FG from color
        RAM, BG from $D021."""
        screen, cs = self._char_layout(ram)
        color_ram = np.frombuffer(
            ram[SCREEN.COLOR_RAM : SCREEN.COLOR_RAM + SCREEN.N_CELLS],
            dtype=np.uint8,
        ).reshape(25, 40)
        bg0 = ram[VIC.D021_BG0] & 0x0F
        bg_col = C64_PALETTE_BGR[bg0]
        img = np.empty((200, 320, 3), dtype=np.uint8)
        img[:, :] = bg_col
        for cy in range(25):
            for cx in range(40):
                code = int(screen[cy, cx])
                fg_col = C64_PALETTE_BGR[color_ram[cy, cx] & 0x0F]
                glyph_off = code * 8
                for row in range(8):
                    bits = cs[glyph_off + row]
                    for col in range(8):
                        if (bits >> (7 - col)) & 1:
                            img[cy * 8 + row, cx * 8 + col] = fg_col
        return img

    def _background_colors(self, ram: bytes) -> tuple[int, int, int]:
        """$D021-$D023, from the tracker where a host-DMA page flip writes them
        on the C64 (see `_vic_bank_base`)."""
        bg0, bg1, bg2 = VIC.D021_BG0, VIC.D022_BG1, VIC.D023_BG2
        if _swap_handler_is_hooked(ram):
            if _installed_is_one_of(ram, (*_HOSTDMA_HANDLERS, *_FLICKER_HANDLERS)):
                bg0 = FRAME_TRACKER_ADDR + HOSTDMA_TRACKER_OFF_BG0
            if _installed_is_one_of(ram, _DMCM_HANDLERS):
                bg1 = FRAME_TRACKER_ADDR + DMCM_HOSTDMA_TRACKER_OFF_BG1
                bg2 = FRAME_TRACKER_ADDR + DMCM_HOSTDMA_TRACKER_OFF_BG2
        return ram[bg0] & 0x0F, ram[bg1] & 0x0F, ram[bg2] & 0x0F

    def _render_mcm(self, ram: bytes) -> np.ndarray:
        """Multicolor text. If color RAM bit 3 = 0, behave as standard text
        (FG = color RAM low 3 bits). If bit 3 = 1, multicolor: 4 colors per
        cell — 00=$D021, 01=$D022, 10=$D023, 11=color RAM low 3 bits."""
        screen, cs = self._char_layout(ram)
        color_ram = np.frombuffer(
            ram[SCREEN.COLOR_RAM : SCREEN.COLOR_RAM + SCREEN.N_CELLS],
            dtype=np.uint8,
        ).reshape(25, 40)
        bg0, bg1, bg2 = self._background_colors(ram)
        img = np.empty((200, 320, 3), dtype=np.uint8)
        img[:, :] = C64_PALETTE_BGR[bg0]
        for cy in range(25):
            for cx in range(40):
                code = int(screen[cy, cx])
                colbyte = color_ram[cy, cx]
                glyph_off = code * 8
                if not (colbyte & 0x08):
                    # Mono: same as standard text.
                    fg_col = C64_PALETTE_BGR[colbyte & 0x07]
                    for row in range(8):
                        bits = cs[glyph_off + row]
                        for col in range(8):
                            if (bits >> (7 - col)) & 1:
                                img[cy * 8 + row, cx * 8 + col] = fg_col
                else:
                    colors = [
                        C64_PALETTE_BGR[bg0],
                        C64_PALETTE_BGR[bg1],
                        C64_PALETTE_BGR[bg2],
                        C64_PALETTE_BGR[colbyte & 0x07],
                    ]
                    for row in range(8):
                        b = cs[glyph_off + row]
                        for col in range(4):
                            pair = (b >> (6 - col * 2)) & 0x03
                            c = colors[pair]
                            x = cx * 8 + col * 2
                            img[cy * 8 + row, x] = c
                            img[cy * 8 + row, x + 1] = c
        return img
