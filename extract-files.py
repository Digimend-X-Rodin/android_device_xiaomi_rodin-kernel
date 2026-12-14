import os
import sys
import shutil
import subprocess
import tempfile
import urllib.request

def error_handler():
    if os.path.isdir(extract_out):
        print(f"Error detected, cleaning temporal working directory {extract_out}")
        shutil.rmtree(extract_out)

def usage():
    print("Usage: python3 extract-files.py <rom-zip>")
    sys.exit(1)

def get_path(filename):
    return os.path.join(extract_out, filename)

def run_command(cmd, check=True):
    if check:
        return subprocess.run(cmd, check=True, shell=True)
    else:
        return subprocess.run(cmd, shell=True)

def main():
    global extract_out
    
    EXTRACT_OTA = "../../../prebuilts/extract-tools/linux-x86/bin/ota_extractor"
    UNPACKBOOTIMG = "../../../system/tools/mkbootimg/unpack_bootimg.py"
    ROM_ZIP = sys.argv[1] if len(sys.argv) > 1 else ""

    try:
        if not os.path.isfile(UNPACKBOOTIMG):
            print(f"Missing {UNPACKBOOTIMG}, are you on the correct directory?")
            sys.exit(1)

        if not os.path.isfile(EXTRACT_OTA):
            print(f"Missing {EXTRACT_OTA}, are you on the correct directory and have built the ota_extractor target?")
            sys.exit(1)

        if not ROM_ZIP or not os.path.isfile(ROM_ZIP):
            usage()

        # Clean and create needed directories
        dirs = [
            "./modules/vendor_dlkm", 
            "./modules/system_dlkm", 
            "./modules/odm_dlkm", 
            "./modules/vendor_boot", 
            "./images", 
            "./images/dtbs"
        ]
        for d in dirs:
            if os.path.isdir(d):
                shutil.rmtree(d)
            os.makedirs(d, exist_ok=True)

        # Extract the OTA package
        extract_out = tempfile.mkdtemp()
        print(f"Using {extract_out} as working directory")

        print(f"Extracting the payload from {ROM_ZIP}")
        run_command(f"unzip {ROM_ZIP} payload.bin -d {extract_out}")

        print("Extracting OTA images")
        run_command(f"{EXTRACT_OTA} -payload {extract_out}/payload.bin -output_dir {extract_out} -partitions boot,dtbo,vendor_boot,vendor_dlkm,system_dlkm")

        # BOOT
        print("Extracting the kernel image from boot.img")
        out = os.path.join(extract_out, "boot-out")
        os.makedirs(out, exist_ok=True)

        print(f"Extracting at {out}")
        run_command(f"python3 {UNPACKBOOTIMG} --boot_img {get_path('boot.img')} --out {out} --format mkbootimg")

        print("Done. Copying the kernel")
        shutil.copy(os.path.join(out, "kernel"), "./images/kernel")

        # Detect format and rename
        fmt = subprocess.check_output(f"file -b ./images/kernel", shell=True).decode().strip()
        if "LZ4" in fmt:
            os.rename("./images/kernel", "./images/Image.lz4")
        elif "gzip" in fmt:
            os.rename("./images/kernel", "./images/Image.gz")
        elif "XZ" in fmt:
            os.rename("./images/kernel", "./images/Image.xz")

        print("Done")

        # VENDOR_BOOT
        print("Extracting the ramdisk kernel modules and DTB")
        out = os.path.join(extract_out, "vendor_boot-out")
        os.makedirs(out, exist_ok=True)

        print(f"Extracting at {out}")
        run_command(f"python3 {UNPACKBOOTIMG} --boot_img {get_path('vendor_boot.img')} --out {out} --format mkbootimg")

        print("Done. Extracting the ramdisk")
        os.makedirs(os.path.join(out, "ramdisk"), exist_ok=True)
        run_command(f"unlz4 {out}/vendor_ramdisk00 {out}/vendor_ramdisk")
        run_command(f"cpio -i -F {out}/vendor_ramdisk -D {out}/ramdisk")

        print("Copying all ramdisk modules")
        # Using a subprocess to mimic 'find' behavior
        modules = subprocess.check_output(f"find {out}/ramdisk -name '*.ko' -o -name 'modules.load*' -o -name 'modules.blocklist'", shell=True).decode().splitlines()
        for module in modules:
            if module.strip():
                shutil.copy(module.strip(), "./modules/vendor_boot/")

        # VENDOR_DLKM
        print("Extracting the dlkm kernel modules")
        out = os.path.join(extract_out, "vendor_dlkm")
        os.makedirs(out, exist_ok=True)

        print(f"Extracting at {out}")
        run_command(f"fsck.erofs --extract={out} {get_path('vendor_dlkm.img')}")

        print("Done. Extracting the vendor dlkm")

        print("Copying all vendor dlkm modules")
        modules = subprocess.check_output(f"find {out}/lib -name '*.ko' -o -name 'modules.load*' -o -name 'modules.blocklist'", shell=True).decode().splitlines()
        for module in modules:
            if module.strip():
                shutil.copy(module.strip(), "./modules/vendor_dlkm/")

        # SYSTEM_DLKM
        print("Extracting the system_dlkm kernel modules")
        out = os.path.join(extract_out, "system_dlkm")
        os.makedirs(out, exist_ok=True)

        print(f"Extracting at {out}")
        run_command(f"fsck.erofs --extract={out} {get_path('system_dlkm.img')}")

        if os.path.isdir(os.path.join(out, "lib/modules")):
            print("Done. Copying all system dlkm modules")
            shutil.copytree(os.path.join(out, "lib/modules/"), "./modules/system_dlkm/", dirs_exist_ok=True)
        else:
            print("WARNING: system_dlkm extraction failed or empty. Checking root...")
            try:
                shutil.copytree(out, "./modules/system_dlkm/", dirs_exist_ok=True)
            except Exception as e:
                print(f"Failed to find any modules: {e}")

        # Extract DTBO and DTBs
        print("Extracting DTBO and DTBs")
        shutil.copy(os.path.join(extract_out, "dtbo.img"), "./images/dtbo.img")

        dtb_file = os.path.join(extract_out, "vendor_boot-out", "dtb")

        if os.path.isfile(dtb_file):
            urllib.request.urlretrieve("https://raw.githubusercontent.com/PabloCastellano/extract-dtb/master/extract_dtb/extract_dtb.py", os.path.join(extract_out, "extract_dtb.py"))
            
            subprocess.run(f"python3 {os.path.join(extract_out, 'extract_dtb.py')} {dtb_file} -o {os.path.join(extract_out, 'dtbs')}", shell=True, capture_output=True)
            
            dtbs_dir = os.path.join(extract_out, "dtbs")
            if os.path.isdir(dtbs_dir) and os.listdir(dtbs_dir):
                # Find and copy .dtb files
                for root, dirs, files in os.walk(dtbs_dir):
                    for file in files:
                        if file.endswith(".dtb"):
                            shutil.copy(os.path.join(root, file), "./images/dtbs/")
                print("DTBs extracted successfully.")
            else:
                print("Error: extract_dtb.py no generó archivos. El formato del DTB podría ser distinto.")
        else:
            print(f"Error: No se encontró el archivo dtb en {os.path.join(extract_out, 'vendor_boot-out/')}")
            # Debug list
            subprocess.run(f"ls -R {os.path.join(extract_out, 'vendor_boot-out/')}", shell=True)

        # Move modules.load files
        print("Moving modules.load files to root with specific names...")
        # vendor_boot: modules.load -> modules.load.vendor_ramdisk
        vendor_boot_ml = "./modules/vendor_boot/modules.load"
        if os.path.isfile(vendor_boot_ml):
            os.rename(vendor_boot_ml, "./modules.load.vendor_ramdisk")
            print("Moved modules.load to modules.load.vendor_ramdisk")

        # vendor_boot: modules.load.recovery -> modules.load.recovery
        vendor_boot_ml_rec = "./modules/vendor_boot/modules.load.recovery"
        if os.path.isfile(vendor_boot_ml_rec):
            os.rename(vendor_boot_ml_rec, "./modules.load.recovery")
            print("Moved modules.load.recovery to root")

        # system_dlkm: modules.load -> modules.load.system
        system_dlkm_ml = "./modules/system_dlkm/modules.load"
        if os.path.isfile(system_dlkm_ml):
            os.rename(system_dlkm_ml, "./modules.load.system")
            print("Moved modules.load to modules.load.system")

        system_dlkm_alias = "./modules/system_dlkm/modules.alias"
        if os.path.isfile(system_dlkm_alias):
            print("cleaning...")
            os.remove(system_dlkm_alias)

        system_dlkm_dep = "./modules/system_dlkm/modules.dep"
        if os.path.isfile(system_dlkm_dep):
            print("cleaning...")
            os.remove(system_dlkm_dep)

        system_dlkm_softdep = "./modules/system_dlkm/modules.softdep"
        if os.path.isfile(system_dlkm_softdep):
            print("cleaning...")
            os.remove(system_dlkm_softdep)

        # vendor_dlkm: modules.load -> modules.load.vendor
        vendor_dlkm_ml_v = "./modules/vendor_dlkm/modules.load"
        if os.path.isfile(vendor_dlkm_ml_v):
            os.rename(vendor_dlkm_ml_v, "./modules.load.vendor")
            print("Moved modules.load to modules.load.vendor")

        dtb_target = "./images/dtbs/01_dtbdump_MT6899.dtb"
        if os.path.isfile(dtb_target):
            os.rename(dtb_target, "./images/dtbs/mt6899.dtb")
            print(f"Renamed {dtb_target} to mt6899.dtb")

        # Git checkout
        print("Checking out Image.lz4")
        subprocess.run("git checkout images/Image.lz4", check=True, shell=True)

        # Cleanup
        shutil.rmtree(extract_out)
        print("Extracted files successfully")

    except Exception as e:
        print(f"An error occurred: {e}")
        if 'extract_out' in locals() and os.path.isdir(extract_out):
            shutil.rmtree(extract_out)
        sys.exit(1)

if __name__ == "__main__":
    main()
